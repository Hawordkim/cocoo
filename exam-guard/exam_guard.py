#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
시험 무선 감시기 (Exam Guard)

Kismet REST API에서 주변 와이파이·블루투스 기기 정보를 받아
시험 전에 측정한 기준선(빈 교실)과 비교하고, 새 기기·핫스팟·데이터 송수신을
감독관용 웹 화면에 경보로 표시한다.

- 통신 내용(페이로드)은 수집하지 않는다. 기기 존재, 신호 세기, 통신량(바이트 수)만 쓴다.
- 모니터 모드 동글이 없어도 보드 내장 와이파이로 일반 스캔(iw scan)을 돌려
  핫스팟·공유기는 찾는다. 이때 통신량은 알 수 없다.
- 표준 라이브러리만 사용한다 (Python 3.9 이상).

실행: python3 exam_guard.py --config /etc/exam-guard/config.json
"""

import argparse
import base64
import csv
import hmac
import io
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "kismet_url": "http://127.0.0.1:2501",
    "kismet_user": "examguard",
    "kismet_pass": "",
    "listen": "0.0.0.0",
    "port": 8080,
    "dashboard_user": "teacher",
    "dashboard_pass": "",
    # 보드에 연결한 모니터(127.0.0.1)에서 열 때는 비밀번호를 묻지 않음
    "local_no_auth": True,
    "data_dir": "/var/lib/exam-guard",
    "poll_sec": 2,
    # 이 시간(초) 안에 신호가 잡힌 기기를 "지금 있는 기기"로 본다
    "window_sec": 30,
    # 이 값(dBm)보다 강한 신호만 교실 안으로 본다 (예: -67은 -60보다 약함)
    "rssi_threshold": -67,
    # 이 값(바이트/초) 이상 오가면 "데이터 송수신"으로 경보
    "data_threshold_bps": 1500,
    # 감시 시작 후 이만큼(바이트) 이상 오가면 「데이터 누적」 경보.
    # 동글이 채널을 돌아가며 들어서 순간 속도는 실제보다 작게 잡히므로 누적량을 함께 본다
    "data_total_threshold": 20000,
    # 내장 와이파이 스캔: "auto"(자동 선택), 인터페이스 이름(예: "wlan0"), "off"(끄기)
    "wifi_scan_iface": "auto",
    # 스캔 간격(초). 한 번 스캔에 3~5초 걸린다
    "wifi_scan_sec": 15,
    # 기기 이름·제조사에 이 단어가 들어가면 경보 (대소문자 무시)
    "suspicious_keywords": [
        "glass", "ray-ban", "rayban", "meta", "xreal", "rokid", "even g1",
        "halliday", "brilliant", "frame", "buds", "airpods", "pods",
        "earbud", "watch", "band", "iphone", "galaxy", "pixel", "xiaomi",
        "redmi", "hotspot", "핫스팟",
    ],
}

# Kismet에서 받아올 필드 (경로, 새 이름)
KISMET_FIELDS = [
    ["kismet.device.base.key", "key"],
    ["kismet.device.base.macaddr", "mac"],
    ["kismet.device.base.phyname", "phy"],
    ["kismet.device.base.type", "type"],
    ["kismet.device.base.commonname", "name"],
    ["kismet.device.base.manuf", "manuf"],
    ["kismet.device.base.first_time", "first_time"],
    ["kismet.device.base.last_time", "last_time"],
    ["kismet.device.base.signal/kismet.common.signal.last_signal", "signal"],
    ["kismet.device.base.signal/kismet.common.signal.max_signal", "max_signal"],
    ["kismet.device.base.packets.total", "packets"],
    ["kismet.device.base.packets.data", "data_packets"],
    ["kismet.device.base.datasize", "datasize"],
    ["kismet.device.base.channel", "channel"],
    # 숨김 SSID 판별 / 숨겨진 이름 복원 / 어느 AP에 붙어 있는지
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.cloaked", "cloaked"],
    ["dot11.device/dot11.device.last_beaconed_ssid_record/dot11.advertisedssid.ssid_len", "ssid_len"],
    ["dot11.device/dot11.device.responded_ssid_map", "responded_ssids"],
    ["dot11.device/dot11.device.advertised_ssid_map", "advertised_ssids"],
    ["dot11.device/dot11.device.last_bssid", "last_bssid"],
]

NULL_MACS = {"", "00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"}


def truthy(x):
    return x is True or (isinstance(x, (int, float)) and x != 0) or str(x).lower() in ("1", "true")


def revealed_ssid(*maps):
    """프로브 응답 등에서 드러난 실제 SSID (숨김이 아닌 것 중 가장 최근)."""
    best, best_t = "", -1
    for m in maps:
        items = m.values() if isinstance(m, dict) else m if isinstance(m, list) else []
        for rec in items:
            if not isinstance(rec, dict):
                continue
            ssid = rec.get("dot11.advertisedssid.ssid")
            if not isinstance(ssid, str):
                continue
            ssid = ssid.replace("\x00", "").strip()
            if not ssid or truthy(rec.get("dot11.advertisedssid.cloaked")):
                continue
            t = rec.get("dot11.advertisedssid.last_time")
            t = t if isinstance(t, (int, float)) else 0
            if t > best_t:
                best, best_t = ssid, t
    return best

LEVEL_RANK = {"none": 0, "white": 0, "info": 1, "warn": 2, "alert": 3}
KIND_LABEL = {
    "ap": "와이파이 AP/핫스팟",
    "wifi": "와이파이 기기",
    "bt": "블루투스 기기",
    "other": "기타",
}


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def now_str(ts=None):
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M:%S")


def fmt_bytes(bps):
    if bps >= 1024 * 1024:
        return f"{bps / 1024 / 1024:.1f} MB"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KB"
    return f"{int(bps)} B"


def kind_of(phy, typ):
    p = (phy or "").lower()
    t = (typ or "").lower()
    if "802.11" in p or "wi-fi" in t or "wifi" in t:
        if re.search(r"\bap\b", t):
            return "ap"
        return "wifi"
    if "bt" in p or "bluetooth" in p or "btle" in t or "br/edr" in t:
        return "bt"
    return "other"


def is_random_mac(mac):
    try:
        return bool(int(mac.split(":")[0], 16) & 0x02)
    except (ValueError, IndexError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# Kismet 클라이언트
# ---------------------------------------------------------------------------

class KismetClient:
    def __init__(self, url, user, password, timeout=6):
        self.url = url.rstrip("/")
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.auth = "Basic " + token
        self.timeout = timeout

    def _request(self, path, form=None):
        headers = {"Authorization": self.auth}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(self.url + path, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def devices_since(self, seconds):
        form = {"json": json.dumps({"fields": KISMET_FIELDS})}
        return self._request(f"/devices/last-time/-{int(seconds)}/devices.json", form)

    def sources(self):
        return self._request("/datasource/all_sources.json")


# ---------------------------------------------------------------------------
# 내장 와이파이 일반 스캔 (모니터 모드 없이 핫스팟·공유기 찾기)
# ---------------------------------------------------------------------------

def freq_to_channel(freq):
    try:
        f = int(float(freq))
    except (TypeError, ValueError):
        return ""
    if f == 2484:
        return "14"
    if 2412 <= f <= 2472:
        return str((f - 2407) // 5)
    if 5150 <= f <= 5895:
        return str((f - 5000) // 5)
    if 5955 <= f <= 7115:
        return str((f - 5950) // 5)
    return str(f)


def decode_ssid(s):
    """iw는 출력할 수 없는 바이트를 \\xNN 으로 보여 준다. 한글 SSID를 되살린다."""
    raw = bytearray()
    i = 0
    while i < len(s):
        if s[i] == "\\" and i + 3 < len(s) and s[i + 1] == "x":
            try:
                raw.append(int(s[i + 2:i + 4], 16))
                i += 4
                continue
            except ValueError:
                pass
        raw.extend(s[i].encode("utf-8"))
        i += 1
    return raw.decode("utf-8", "replace").replace("\x00", "").strip()


BSS_RE = re.compile(r"^BSS ([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})")


def parse_iw_scan(text, now):
    out = {}
    cur = None
    for line in text.splitlines():
        m = BSS_RE.match(line)
        if m:
            cur = {"mac": m.group(1).lower(), "ssid": "", "signal": None, "freq": "", "seen": now}
            out[cur["mac"]] = cur
            continue
        if cur is None or not line.startswith("\t") or line.startswith("\t\t"):
            continue
        s = line[1:]
        if s.startswith("signal:"):
            try:
                cur["signal"] = int(round(float(s.split()[1])))
            except (IndexError, ValueError):
                pass
        elif s.startswith("freq:"):
            parts = s.split()
            cur["freq"] = parts[1] if len(parts) > 1 else ""
        elif s.startswith("SSID:") and not cur["ssid"]:
            cur["ssid"] = decode_ssid(s[5:].lstrip(" "))
        elif s.startswith("last seen:") and s.endswith("ago"):
            try:  # "last seen: 120 ms ago"
                cur["seen"] = now - int(s.split()[2]) / 1000.0
            except (IndexError, ValueError):
                pass
    return out


class WifiScanner:
    def __init__(self, cfg):
        self.want = str(cfg.get("wifi_scan_iface", "auto") or "").strip()
        self.enabled = self.want.lower() not in ("", "off", "none", "false", "0")
        self.interval = max(5, int(cfg.get("wifi_scan_sec", 15)))
        # 커널 캐시가 비는 것까지 감안해 최근 두어 번 스캔 결과까지 유지
        self.keep = max(int(cfg.get("window_sec", 30)), self.interval * 2 + 10)
        self.lock = threading.Lock()
        self.iface = ""
        self.ok = False
        self.err = "시작 전"
        self.bss = {}
        self.tried_up = False

    def _pick_iface(self):
        if self.want.lower() != "auto":
            return self.want
        base = "/sys/class/net"
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return ""
        for name in names:
            path = os.path.join(base, name)
            if name.startswith("wlmon") or not os.path.exists(os.path.join(path, "phy80211")):
                continue  # wlmon0 은 Kismet이 쓰는 동글
            try:
                with open(os.path.join(path, "type")) as f:
                    if f.read().strip() != "1":  # 803 = 이미 모니터 모드
                        continue
            except OSError:
                continue
            return name
        return ""

    def _set(self, ok, err):
        with self.lock:
            changed = (ok, err) != (self.ok, self.err)
            self.ok, self.err = ok, err
        if changed:
            print(f"[내장WiFi] {self.iface or '-'}: {'스캔 정상' if ok else err}", flush=True)

    def _iw(self, *args):
        return subprocess.run(["iw", "dev", self.iface, *args], capture_output=True,
                              text=True, errors="replace", timeout=30)

    def run(self):
        while True:
            t0 = time.time()
            try:
                self.scan_once()
            except Exception as e:  # 스레드가 죽지 않게
                self._set(False, f"스캔 오류: {e!r}")
            time.sleep(max(1.0, self.interval - (time.time() - t0)))

    def scan_once(self):
        iface = self._pick_iface()
        if not iface:
            self.iface = ""
            self._set(False, "내장 와이파이를 찾지 못함")
            return
        self.iface = iface
        r = self._iw("scan")
        err = (r.stderr or "").strip()
        if r.returncode != 0 and ("(-100)" in err or "down" in err.lower()) and not self.tried_up:
            self.tried_up = True  # 꺼져 있으면 한 번만 켜 본다
            subprocess.run(["ip", "link", "set", "dev", iface, "up"], capture_output=True, timeout=10)
            time.sleep(1)
            r = self._iw("scan")
            err = (r.stderr or "").strip()
        if r.returncode != 0 and ("(-16)" in err or "busy" in err.lower()):
            # NetworkManager 등이 이미 스캔 중이면 그 결과를 빌려 쓴다
            r = self._iw("scan", "dump")
            err = (r.stderr or "").strip()
        if r.returncode != 0:
            low = err.lower()
            if "not permitted" in low:
                msg = "권한 없음 (서비스 설정 확인)"
            elif "(-19)" in err or "no such device" in low:
                msg = f"{iface} 없음"
            elif "(-132)" in err or "rf-kill" in low:
                msg = "rfkill로 막혀 있음"
            elif "(-100)" in err or "down" in low:
                msg = f"{iface} 꺼져 있음"
            elif "(-95)" in err or "not supported" in low:
                msg = "이 칩은 스캔을 지원하지 않음"
            else:
                msg = f"스캔 실패: {err[:120] or r.returncode}"
            self._set(False, msg)
            return
        now = time.time()
        found = parse_iw_scan(r.stdout, now)
        with self.lock:
            self.bss.update(found)
            for mac in [m for m, b in self.bss.items() if now - b["seen"] > self.keep]:
                del self.bss[mac]
        self._set(True, "")

    def devices(self):
        with self.lock:
            return [{
                "key": "scan-" + b["mac"],
                "mac": b["mac"],
                "phy": "IEEE802.11",
                "type": "Wi-Fi AP",
                "name": b["ssid"],
                "manuf": "",
                "signal": b["signal"],
                "datasize": 0,
                "channel": freq_to_channel(b["freq"]),
                "source": "scan",
            } for b in self.bss.values()]

    def source_info(self):
        with self.lock:
            return {"name": "내장WiFi", "interface": self.iface, "running": self.ok,
                    "error": self.err, "channel": ""}


# ---------------------------------------------------------------------------
# 감시 로직
# ---------------------------------------------------------------------------

class Guard:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.kismet = KismetClient(cfg["kismet_url"], cfg["kismet_user"], cfg["kismet_pass"])

        self.data_dir = cfg["data_dir"]
        self.session_dir = os.path.join(self.data_dir, "sessions")
        os.makedirs(self.session_dir, exist_ok=True)
        self.state_path = os.path.join(self.data_dir, "state.json")

        self.settings = {
            "rssi_threshold": int(cfg["rssi_threshold"]),
            "data_threshold_bps": int(cfg["data_threshold_bps"]),
        }
        self.data_total_threshold = int(cfg.get("data_total_threshold", 20000))
        self.keywords = [k.lower() for k in cfg.get("suspicious_keywords", [])]

        self.mode = "idle"            # idle | baseline | monitoring
        self.baseline_until = 0.0
        self.whitelist = {}           # key -> {label, reason, added}
        self.devices = {}             # key -> 현재 보이는 기기 정보
        self.prev = {}                # key -> (t, datasize, peak_bps)
        self.total = {}               # key -> 감시(또는 기준선) 시작 후 잡힌 데이터 바이트
        self.first_seen = {}          # key -> 이번 세션에서 처음 본 시각
        self.levels = {}              # key -> 이번 감시 중 기록한 최고 단계
        self.revealed = {}            # key -> 이번 감시 중 기록한 숨김 SSID 실제 이름
        self.events = []              # 이번 세션 이벤트
        self.event_seq = 0
        self.session_path = None
        self.session_started = None

        self.kismet_ok = False
        self.kismet_err = "아직 연결 전"
        self.sources = []
        self.sources_t = 0.0

        sc = WifiScanner(cfg)
        self.scanner = sc if sc.enabled else None

        self._load_state()

    # ----- 상태 저장 -----

    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f)
            self.whitelist = st.get("whitelist", {})
            self.settings.update(st.get("settings", {}))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            print(f"[경고] 상태 파일을 읽지 못함: {e}", flush=True)

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"whitelist": self.whitelist, "settings": self.settings},
                      f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_path)

    def _white_macs(self):
        return {str(w.get("mac", "")).lower() for w in self.whitelist.values() if w.get("mac")}

    def _is_white(self, v, macs=None):
        if v["key"] in self.whitelist:
            return True
        macs = self._white_macs() if macs is None else macs
        return bool(v["mac"]) and v["mac"].lower() in macs

    # ----- 이벤트 -----

    def _event(self, level, text, key=None, extra=None):
        self.event_seq += 1
        ev = {
            "id": self.event_seq,
            "time": time.time(),
            "time_str": now_str(),
            "level": level,
            "text": text,
            "key": key,
        }
        if extra:
            ev.update(extra)
        self.events.append(ev)
        if len(self.events) > 2000:
            self.events = self.events[-2000:]
        if self.session_path:
            try:
                with open(self.session_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            except OSError as e:
                print(f"[경고] 세션 기록 실패: {e}", flush=True)

    # ----- 폴링 -----

    def poll_forever(self):
        while True:
            start = time.time()
            try:
                self.poll_once()
            except Exception as e:  # 루프가 죽지 않게
                print(f"[오류] poll: {e!r}", flush=True)
            time.sleep(max(0.2, self.cfg["poll_sec"] - (time.time() - start)))

    def poll_once(self):
        now = time.time()
        raw, kis_ok, kis_err = [], True, ""
        try:
            raw = self.kismet.devices_since(self.cfg["window_sec"])
        except urllib.error.HTTPError as e:
            kis_ok = False
            kis_err = "Kismet 로그인 실패 (비밀번호 확인)" if e.code in (401, 403) else f"Kismet HTTP {e.code}"
        except Exception as e:
            kis_ok, kis_err = False, f"Kismet 연결 실패: {e}"
        if not isinstance(raw, list):
            raw = []

        if kis_ok and now - self.sources_t > 10:
            self._refresh_sources()

        # 내장 와이파이 스캔 결과를 합친다 (Kismet이 이미 본 MAC은 Kismet 쪽을 쓴다)
        if self.scanner:
            scan_list = self.scanner.devices()
            scan_macs = {d["mac"] for d in scan_list}
            seen = set()
            for d in raw:
                if isinstance(d, dict):
                    m = str(d.get("mac") or "").lower()
                    seen.add(m)
                    if m in scan_macs:
                        d["_also_scan"] = True  # 동글과 내장 스캔 둘 다 본 기기
            raw = raw + [d for d in scan_list if d["mac"] not in seen]

        with self.lock:
            self.kismet_ok, self.kismet_err = kis_ok, kis_err
            if not kis_ok:
                self.sources = []
            current = {}
            for d in raw:
                if not isinstance(d, dict):
                    continue
                v = self._normalize(d, now)
                if v:
                    current[v["key"]] = v
            self._evaluate(current)
            self.devices = current

            if self.mode == "baseline":
                for key, v in current.items():
                    if key not in self.whitelist:
                        self.whitelist[key] = {
                            "label": v["label"], "reason": "기준선", "added": now, "mac": v["mac"]}
                if now >= self.baseline_until:
                    self.mode = "idle"
                    self._save_state()
                    self._event("info", f"기준선 측정 완료: 기기 {len(self.whitelist)}개 등록")
            elif self.mode == "monitoring":
                for key, v in current.items():
                    if v["whitelisted"]:
                        continue
                    if v["hidden"] and v["real_ssid"] and self.revealed.get(key) != v["real_ssid"]:
                        self.revealed[key] = v["real_ssid"]
                        lv = v["level"] if v["level"] in ("warn", "alert") else "info"
                        self._event(lv, f"[숨김 SSID 이름 확인] '{v['real_ssid']}' (…{v['mac_short']})",
                                    key=key,
                                    extra={"signal": v["signal"], "kind": v["kind"], "mac": v["mac"]})
                    level = v["level"]
                    prev_level = self.levels.get(key, "none")
                    if level in ("warn", "alert") and LEVEL_RANK[level] > LEVEL_RANK[prev_level]:
                        self.levels[key] = level
                        word = "경고" if level == "alert" else "주의"
                        self._event(level, f"[{word}] {v['label']} — {', '.join(v['reasons'])}",
                                    key=key,
                                    extra={"signal": v["signal"], "kind": v["kind"], "mac": v["mac"]})

    def _refresh_sources(self):
        self.sources_t = time.time()
        try:
            raw = self.kismet.sources()
        except Exception:
            return
        out = []
        for s in raw if isinstance(raw, list) else []:
            if not isinstance(s, dict):
                continue
            out.append({
                "name": s.get("kismet.datasource.name", "?"),
                "interface": s.get("kismet.datasource.interface", ""),
                "running": bool(s.get("kismet.datasource.running", 0)),
                "error": s.get("kismet.datasource.error_reason", "") if s.get("kismet.datasource.error", 0) else "",
                "channel": s.get("kismet.datasource.channel", ""),
            })
        with self.lock:
            self.sources = out

    def _normalize(self, d, now):
        key = str(d.get("key") or d.get("mac") or "")
        if not key:
            return None
        mac = str(d.get("mac") or "")
        kind = kind_of(d.get("phy"), d.get("type"))
        name = str(d.get("name") or "").strip()
        manuf = str(d.get("manuf") or "").strip()
        if manuf.lower() in ("unknown", ""):
            manuf = ""
        if not name or name == mac:
            name = ""

        sig = d.get("signal")
        try:
            sig = int(sig)
        except (TypeError, ValueError):
            sig = None
        if sig == 0:  # Kismet은 측정값이 없으면 0을 준다
            sig = None

        try:
            datasize = int(d.get("datasize") or 0)
        except (TypeError, ValueError):
            datasize = 0
        bps, peak = 0.0, 0.0
        if key in self.prev:
            pt, pds, ppeak = self.prev[key]
            dt = now - pt
            if datasize >= pds:
                self.total[key] = self.total.get(key, 0) + (datasize - pds)
            if dt > 0.5 and datasize >= pds:
                bps = (datasize - pds) / dt
            peak = max(bps, ppeak * 0.6)  # 짧은 순간 송수신도 몇 초간 유지
        self.prev[key] = (now, datasize, peak)

        if key not in self.first_seen:
            self.first_seen[key] = now

        # 숨김 SSID: 비콘에 이름이 비어 있거나 0으로 채워져 있음. 누가 접속하면 이름이 드러난다.
        hidden, real = False, ""
        if kind == "ap":
            if d.get("source") == "scan":
                hidden = not name
            else:
                real = revealed_ssid(d.get("responded_ssids"), d.get("advertised_ssids"))
                hidden = truthy(d.get("cloaked")) or not (name or real)
            if hidden:
                real = real or name
            else:
                real = ""
        last_bssid = d.get("last_bssid")
        last_bssid = last_bssid.lower() if isinstance(last_bssid, str) else ""
        if last_bssid in NULL_MACS or last_bssid == mac.lower():
            last_bssid = ""

        tail = mac[-5:] if len(mac) >= 5 else mac
        if kind == "ap" and hidden:
            label = f"{real} (숨김 SSID)" if real else f"숨김 SSID 와이파이 …{tail}"
        elif name:
            label = name
        elif kind == "ap":
            label = f"이름 없는 와이파이 …{tail}"
        elif kind == "wifi" and is_random_mac(mac):
            label = f"휴대폰 추정 (무작위 MAC …{tail})"
        elif manuf:
            label = f"{manuf} 기기 …{tail}"
        else:
            label = f"이름 없는 기기 …{tail}"
        # 어느 수신기로 잡혔는지: dongle(외장 동글) / scan(내장 와이파이 스캔) / bt(블루투스)
        if d.get("source") == "scan":
            via = ["scan"]
        elif kind == "bt":
            via = ["bt"]
        else:
            via = ["dongle"] + (["scan"] if d.get("_also_scan") else [])
        v = {
            "key": key,
            "mac": mac,
            "via": via,
            "mac_short": mac[-8:] if len(mac) >= 8 else mac,
            "kind": kind,
            "kind_label": KIND_LABEL[kind],
            "type": d.get("type") or "",
            "name": name,
            "manuf": manuf,
            "label": label,
            "signal": sig,
            "bps": round(peak),
            "total_bytes": self.total.get(key, 0),
            "total_str": fmt_bytes(self.total.get(key, 0)),
            "scan_only": d.get("source") == "scan",
            "bps_str": "측정 불가 (스캔)" if d.get("source") == "scan" else fmt_bytes(peak) + "/s",
            "channel": d.get("channel") or "",
            "random_mac": is_random_mac(mac),
            "first_seen": self.first_seen[key],
            "first_seen_str": now_str(self.first_seen[key]),
            "whitelisted": False,
            "hidden": hidden,
            "real_ssid": real,
            "last_bssid": last_bssid,
            "clients": 0,
            "ap_label": "",
            "level": "info",
            "reasons": [],
        }
        return v

    def _evaluate(self, devs):
        """기준선 여부 → 기기-AP 연결 관계 → 단계 판정 (devs: key → 기기)."""
        macs = self._white_macs()
        aps = {}
        for v in devs.values():
            v["whitelisted"] = self._is_white(v, macs)
            if v["kind"] == "ap" and v["mac"]:
                aps[v["mac"].lower()] = v
                v["clients"] = 0
        for v in devs.values():
            ap = aps.get(v["last_bssid"]) if v["kind"] != "ap" else None
            v["ap_label"] = ap["label"] if ap else ""
            if ap:
                ap["clients"] += 1
        for v in devs.values():
            ap = aps.get(v["last_bssid"]) if v["kind"] != "ap" else None
            v["level"], v["reasons"] = self._assess(v, ap)

    def _assess(self, v, ap=None):
        if v["whitelisted"]:
            return "white", ["기준선 기기"]
        thr = self.settings["rssi_threshold"]
        sig = v["signal"]
        # 교실 안(신호 강함)에 있는, 기준선에 없던 AP에 붙어 있는 기기
        ap_near = (ap is not None and not ap["whitelisted"]
                   and ap["signal"] is not None and ap["signal"] >= thr)
        if (sig is None or sig < thr) and not ap_near:
            if v["kind"] == "ap" and v["hidden"]:
                return "warn", ["숨김 SSID 와이파이 (약한 신호)"]
            return "info", ["약한 신호 (교실 밖 추정)"]
        reasons = []
        level = "warn"
        if v["kind"] == "ap":
            reasons.append("숨김 SSID 핫스팟/AP" if v["hidden"] else "핫스팟/AP 신호")
            if v["clients"]:
                reasons.append(f"연결된 기기 {v['clients']}대")
            level = "alert"
        if ap_near:
            reasons.append(f"'{ap['label']}'에 연결됨")
            level = "alert"
        if v["bps"] >= self.settings["data_threshold_bps"]:
            reasons.append(f"데이터 송수신 {v['bps_str']}")
            level = "alert"
        elif v["total_bytes"] >= self.data_total_threshold:
            reasons.append(f"데이터 누적 {v['total_str']}")
            level = "alert"
        hay = f"{v['name']} {v['real_ssid']} {v['manuf']}".lower()
        hit = next((k for k in self.keywords if k and k in hay), None)
        if hit:
            reasons.append(f"의심 기기명 '{hit}'")
            level = "alert"
        if level == "warn":
            reasons.append("기준선에 없던 기기")
        return level, reasons

    # ----- 조작 -----

    def start_baseline(self, minutes):
        minutes = max(0.5, min(30.0, float(minutes)))
        with self.lock:
            self.whitelist = {}
            self.levels = {}
            self.revealed = {}
            self.total = {}
            self.mode = "baseline"
            self.baseline_until = time.time() + minutes * 60
            self._event("info", f"기준선 측정 시작 ({minutes:g}분) — 교실을 비워 주세요")

    def start_monitoring(self):
        with self.lock:
            if self.mode == "monitoring":
                return
            self.mode = "monitoring"
            self.levels = {}
            self.revealed = {}
            self.total = {}
            self.events = []
            self.session_started = time.time()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            self.session_path = os.path.join(self.session_dir, f"{stamp}.jsonl")
            note = "" if self.whitelist else " (기준선 없음: 모든 기기가 표시됨)"
            self._event("info", f"감시 시작{note}")

    def stop_monitoring(self):
        with self.lock:
            if self.mode != "monitoring":
                return
            alerts = sum(1 for e in self.events if e["level"] == "alert")
            warns = sum(1 for e in self.events if e["level"] == "warn")
            self._event("info", f"감시 종료 — 경고 {alerts}건, 주의 {warns}건")
            self.mode = "idle"
            self.session_path = None

    def ignore(self, key):
        with self.lock:
            v = self.devices.get(key)
            label = v["label"] if v else key
            self.whitelist[key] = {"label": label, "reason": "감독관 제외", "added": time.time(),
                                   "mac": v["mac"] if v else ""}
            self._save_state()
            self._event("info", f"제외 처리: {label}", key=key)

    def clear_whitelist(self):
        with self.lock:
            self.whitelist = {}
            self.levels = {}
            self.revealed = {}
            self._save_state()
            self._event("info", "기준선 초기화")

    def update_settings(self, data):
        with self.lock:
            if "rssi_threshold" in data:
                self.settings["rssi_threshold"] = max(-100, min(-20, int(data["rssi_threshold"])))
            if "data_threshold_bps" in data:
                self.settings["data_threshold_bps"] = max(100, min(10_000_000, int(data["data_threshold_bps"])))
            self._save_state()

    def delete_sessions(self):
        with self.lock:
            n = 0
            for fn in os.listdir(self.session_dir):
                if fn.endswith(".jsonl"):
                    try:
                        os.remove(os.path.join(self.session_dir, fn))
                        n += 1
                    except OSError:
                        pass
            self.events = []
            self.session_path = None if self.mode != "monitoring" else self.session_path
            return n

    # ----- 조회 -----

    def status(self, include_white=False):
        with self.lock:
            # 판정은 설정이 바뀌었을 수 있으니 다시 계산
            self._evaluate(self.devices)
            devs = list(self.devices.values())
            if not include_white:
                devs = [v for v in devs if not v["whitelisted"]]
            devs.sort(key=lambda v: (-LEVEL_RANK.get(v["level"], 0),
                                     -(v["signal"] if v["signal"] is not None else -999)))
            counts = {"alert": 0, "warn": 0, "info": 0}
            for v in self.devices.values():
                if v["level"] in counts:
                    counts[v["level"]] += 1
            overall = "alert" if counts["alert"] else "warn" if counts["warn"] else "ok"
            aps = {}
            for v in self.devices.values():
                if v["kind"] == "ap" and v["mac"]:
                    aps[v["mac"].lower()] = {k: v[k] for k in (
                        "key", "mac", "mac_short", "label", "hidden", "whitelisted", "level",
                        "signal", "channel", "via", "clients")}
            return {
                "mode": self.mode,
                "overall": overall if self.mode == "monitoring" else "idle",
                "baseline_remaining": max(0, int(self.baseline_until - time.time())) if self.mode == "baseline" else 0,
                "whitelist_count": len(self.whitelist),
                "visible_count": len(self.devices),
                "counts": counts,
                "settings": self.settings,
                "kismet_ok": self.kismet_ok,
                "kismet_err": self.kismet_err,
                "sources": self.sources + ([self.scanner.source_info()] if self.scanner else []),
                "collector_ok": self.kismet_ok or bool(self.scanner and self.scanner.ok),
                "devices": devs[:200],
                "aps": aps,
                "events": list(reversed(self.events[-200:])),
                "session_started": now_str(self.session_started) if self.session_started and self.mode == "monitoring" else None,
                "server_time": now_str(),
            }

    def session_csv(self):
        with self.lock:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["시각", "단계", "내용", "MAC", "신호(dBm)", "종류"])
            for e in self.events:
                w.writerow([
                    datetime.fromtimestamp(e["time"]).strftime("%Y-%m-%d %H:%M:%S"),
                    {"alert": "경고", "warn": "주의", "info": "정보"}.get(e["level"], e["level"]),
                    e["text"], e.get("mac", ""), e.get("signal", ""),
                    KIND_LABEL.get(e.get("kind", ""), ""),
                ])
            return "﻿" + buf.getvalue()  # 엑셀 한글 깨짐 방지(BOM)


# ---------------------------------------------------------------------------
# 웹 서버
# ---------------------------------------------------------------------------

def make_handler(guard, cfg):
    expected = "Basic " + base64.b64encode(
        f"{cfg['dashboard_user']}:{cfg['dashboard_pass']}".encode()).decode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "ExamGuard/1.0"

        def log_message(self, fmt, *args):
            pass  # 접속 로그는 남기지 않음

        def _local_screen(self):
            """보드 자기 화면에서 연 요청인지 (주소와 Host 모두 로컬일 때만)."""
            if not cfg.get("local_no_auth", True):
                return False
            if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return False
            port = cfg.get("port", 8080)
            host = (self.headers.get("Host") or "").lower()
            return host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

        def _authorized(self):
            if not cfg.get("dashboard_pass") or self._local_screen():
                return True
            got = self.headers.get("Authorization", "")
            return hmac.compare_digest(got.encode(), expected.encode())

        def _same_origin(self):
            """다른 사이트가 몰래 보낸 POST를 막는다."""
            origin = self.headers.get("Origin")
            if not origin or origin == "null":
                return origin is None
            return urllib.parse.urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").lower()

        def _deny(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Exam Guard", charset="UTF-8"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send(self, code, body, ctype):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            try:
                return json.loads(self.rfile.read(min(n, 65536)).decode("utf-8"))
            except ValueError:
                return {}

        def do_GET(self):
            if not self._authorized():
                return self._deny()
            path, _, query = self.path.partition("?")
            q = urllib.parse.parse_qs(query)
            if path in ("/", "/index.html"):
                return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
            if path == "/api/status":
                return self._json(guard.status(include_white=q.get("all", ["0"])[0] == "1"))
            if path == "/api/session.csv":
                body = guard.session_csv().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                fname = datetime.now().strftime("exam-guard-%Y%m%d-%H%M.csv")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._authorized():
                return self._deny()
            if not self._same_origin():
                return self._json({"ok": False, "error": "다른 사이트에서 보낸 요청은 받지 않아요."}, 403)
            data = self._body()
            try:
                if self.path == "/api/baseline":
                    guard.start_baseline(data.get("minutes", 3))
                elif self.path == "/api/monitor/start":
                    guard.start_monitoring()
                elif self.path == "/api/monitor/stop":
                    guard.stop_monitoring()
                elif self.path == "/api/ignore":
                    guard.ignore(str(data.get("key", "")))
                elif self.path == "/api/whitelist/clear":
                    guard.clear_whitelist()
                elif self.path == "/api/settings":
                    guard.update_settings(data)
                elif self.path == "/api/sessions/delete":
                    return self._json({"ok": True, "deleted": guard.delete_sessions()})
                else:
                    return self._json({"error": "not found"}, 404)
            except (ValueError, TypeError) as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            self._json({"ok": True})

    return Handler


# ---------------------------------------------------------------------------
# 감독관 화면 (HTML)
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>시험 무선 감시</title>
<style>
  :root {
    --bg: #f4f5f7; --card: #fff; --ink: #1d2433; --muted: #6b7385; --line: #e3e6ec;
    --ok: #1f9d55; --warn: #d98a00; --alert: #d93025; --info: #8a93a6; --accent: #2f5bea;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, "Apple SD Gothic Neo", "Noto Sans KR", "Malgun Gothic", sans-serif;
         background: var(--bg); color: var(--ink); font-size: 15px; }
  header { padding: 14px 16px 6px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  h1 { font-size: 18px; margin: 0 8px 0 0; }
  .chip { font-size: 12px; padding: 3px 8px; border-radius: 999px; background: #e8ebf1; color: var(--muted); }
  .chip.on { background: #e3f4ea; color: var(--ok); }
  .chip.off { background: #fde8e6; color: var(--alert); }
  main { padding: 6px 16px 40px; max-width: 900px; margin: 0 auto; }
  @media (min-width: 1200px) {
    main { max-width: 1680px; }
    .groups, .loose { display: grid; grid-template-columns: repeat(auto-fill, minmax(420px, 1fr)); gap: 10px; align-items: start; }
    .groups .grp, .loose .dev { margin-bottom: 0; }
  }
  .banner { border-radius: 14px; padding: 18px; color: #fff; margin: 6px 0 12px; }
  .banner .big { font-size: 26px; font-weight: 800; }
  .banner .sub { opacity: .92; margin-top: 4px; }
  .b-ok { background: var(--ok); } .b-warn { background: var(--warn); }
  .b-alert { background: var(--alert); animation: pulse 1.2s infinite; }
  .b-idle { background: #5b6478; } .b-base { background: var(--accent); }
  @keyframes pulse { 50% { filter: brightness(1.15); } }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px; margin-bottom: 12px; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button, select, input { font: inherit; }
  button { border: 0; border-radius: 10px; padding: 10px 14px; background: #e8ebf1; color: var(--ink); cursor: pointer; }
  button.primary { background: var(--accent); color: #fff; }
  button.danger { background: var(--alert); color: #fff; }
  button.small { padding: 6px 10px; font-size: 13px; }
  select, input[type=number] { padding: 8px; border: 1px solid var(--line); border-radius: 8px; background: #fff; }
  details summary { cursor: pointer; color: var(--muted); }
  .dev { border-left: 6px solid var(--info); padding: 10px 12px; border-radius: 10px; background: var(--card);
         border-top: 1px solid var(--line); border-right: 1px solid var(--line); border-bottom: 1px solid var(--line);
         margin-bottom: 8px; }
  .dev .hd { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; margin-bottom: 4px; }
  .dev .hd button { flex: none; white-space: nowrap; }
  .dev .m, .dev .r { margin-top: 3px; }
  .dev.alert .why { color: var(--alert); font-weight: 600; } .dev.warn .why { color: #a86a00; font-weight: 600; }
  .dev.alert { border-left-color: var(--alert); } .dev.warn { border-left-color: var(--warn); }
  .dev.white { border-left-color: var(--ok); opacity: .7; }
  .dev .t { font-weight: 700; word-break: break-all; }
  .dev .m { color: var(--muted); font-size: 13px; }
  .dev .r { font-size: 13px; }
  .lv { font-size: 12px; font-weight: 700; padding: 2px 7px; border-radius: 6px; color: #fff; margin-right: 6px; }
  .lv.alert { background: var(--alert); } .lv.warn { background: var(--warn); }
  .lv.info { background: var(--info); } .lv.white { background: var(--ok); }
  .tag { font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 6px; margin-left: 6px;
         border: 1px solid var(--alert); color: var(--alert); vertical-align: 2px; white-space: nowrap; }
  .bar { display: inline-block; width: 70px; height: 7px; background: #e8ebf1; border-radius: 4px; vertical-align: middle; overflow: hidden; }
  .bar > i { display: block; height: 100%; background: var(--accent); }
  .ev { font-size: 13px; padding: 6px 0; border-bottom: 1px dashed var(--line); }
  .ev .tm { color: var(--muted); margin-right: 6px; font-variant-numeric: tabular-nums; }
  .ev.alert { color: var(--alert); font-weight: 600; } .ev.warn { color: #a86a00; }
  .muted { color: var(--muted); } .err { color: var(--alert); }
  h2 { font-size: 15px; margin: 4px 0 8px; }
  h3 { font-size: 14px; margin: 14px 0 8px; color: var(--muted); }
  .seg { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 10px; }
  .seg button { padding: 7px 12px; font-size: 13px; border-radius: 999px; background: #e8ebf1; }
  .seg button.on { background: var(--ink); color: #fff; }
  .seg button .n { opacity: .7; margin-left: 4px; }
  .src { font-size: 11px; padding: 1px 6px; border-radius: 6px; background: #eef1f6; color: var(--muted);
         margin-left: 6px; vertical-align: 2px; white-space: nowrap; font-weight: 600; }
  .grp { background: var(--card); border: 1px solid var(--line); border-radius: 12px; margin-bottom: 10px; overflow: hidden; }
  .grp > .dev { margin: 0; border: 0; border-left: 6px solid var(--info); border-radius: 0;
                border-bottom: 1px solid var(--line); }
  .grp > .dev.alert { border-left-color: var(--alert); } .grp > .dev.warn { border-left-color: var(--warn); }
  .grp > .dev.white { border-left-color: var(--ok); opacity: 1; background: #f7faf8; }
  .grp.ghost > .dev .t { color: var(--muted); }
  .kids { position: relative; padding: 2px 10px 6px 30px; }
  .kids::before { content: ""; position: absolute; left: 16px; top: 0; bottom: 18px; border-left: 2px solid var(--line); }
  .kid { position: relative; display: flex; gap: 8px; align-items: flex-start; padding: 8px 0; border-bottom: 1px dashed var(--line); }
  .kid::before { content: ""; position: absolute; left: -14px; top: 17px; width: 10px; border-top: 2px solid var(--line); }
  .kid:last-child { border-bottom: 0; }
  .kid .kt { flex: 1; min-width: 0; }
  .kid .nm { font-weight: 700; word-break: break-all; }
  .kid .lv { flex: none; margin-top: 1px; }
  .kid button { flex: none; }
  .kid .why, .kid .m { font-size: 13px; margin-top: 2px; }
  .kid .m { color: var(--muted); }
  .kid.alert .why { color: var(--alert); font-weight: 600; } .kid.warn .why { color: #a86a00; font-weight: 600; }
  .kid.none { color: var(--muted); font-size: 13px; }
  .kid.none::before { display: none; }
  label.inline { display: inline-flex; align-items: center; gap: 6px; }
</style>
</head>
<body>
<header>
  <h1>시험 무선 감시</h1>
  <span id="modeChip" class="chip">-</span>
  <span id="srcChips"></span>
  <span id="clock" class="chip"></span>
</header>
<main>
  <div id="banner" class="banner b-idle"><div class="big">연결 중…</div><div class="sub"></div></div>

  <div class="card">
    <div class="row">
      <select id="baseMin" aria-label="기준선 측정 시간">
        <option value="1">1분</option><option value="3" selected>3분</option><option value="5">5분</option>
      </select>
      <button id="btnBase">빈 교실 기준선 측정</button>
      <button id="btnStart" class="primary">감시 시작</button>
      <button id="btnStop" class="danger">감시 종료</button>
      <label class="inline"><input type="checkbox" id="sound"> 알림음</label>
    </div>
    <div id="hint" class="muted" style="margin-top:8px;font-size:13px"></div>
    <details style="margin-top:10px">
      <summary>설정 · 기록</summary>
      <div style="margin-top:10px" class="row">
        <label class="inline">교실 안 기준
          <input type="range" id="rssi" min="-90" max="-40" step="1"> <b id="rssiVal"></b> dBm</label>
      </div>
      <div class="muted" style="font-size:12px;margin:4px 0 8px">이 값보다 강한 신호만 교실 안으로 봐요. 옆 교실이 자꾸 잡히면 숫자를 올리세요(예: -67 → -60).</div>
      <div class="row">
        <label class="inline">데이터 송수신 경보 <input type="number" id="dthr" min="100" step="100" style="width:110px"> B/s</label>
        <button id="btnSave" class="small">설정 저장</button>
      </div>
      <div class="row" style="margin-top:10px">
        <a href="/api/session.csv"><button class="small">이번 기록 CSV</button></a>
        <button id="btnClearWL" class="small">기준선 초기화</button>
        <button id="btnDelLogs" class="small">저장된 기록 전부 삭제</button>
        <label class="inline"><input type="checkbox" id="showAll"> 기준선 기기도 보기</label>
      </div>
    </details>
  </div>

  <h2>감지된 기기 <span id="devCount" class="muted"></span></h2>
  <div class="seg" id="viaSeg"></div>
  <div id="devs"></div>

  <h2 style="margin-top:16px">기록</h2>
  <div class="card" id="events"></div>
</main>

<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let lastEventId = null, settingsLoaded = false, audioCtx = null;

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) };
  const r = await fetch(path, opt);
  if (!r.ok) throw new Error(r.status);
  return r.json();
}

function beep() {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const o = audioCtx.createOscillator(), g = audioCtx.createGain();
    o.type = "square"; o.frequency.value = 880; g.gain.value = 0.15;
    o.connect(g); g.connect(audioCtx.destination); o.start();
    setTimeout(() => { o.frequency.value = 660; }, 180);
    setTimeout(() => o.stop(), 400);
  } catch (e) {}
  if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
}

function sigBar(sig) {
  if (sig === null || sig === undefined) return '<span class="muted">신호 -</span>';
  const pct = Math.max(0, Math.min(100, (sig + 90) / 60 * 100));
  return `${sig} dBm <span class="bar"><i style="width:${pct}%"></i></span>`;
}

const LV = { alert: "경고", warn: "주의", info: "참고", white: "기준선" };
const RANK = { white: 0, info: 1, warn: 2, alert: 3 };
const VIA = [["all", "전체"], ["dongle", "외장 동글"], ["scan", "내장 WiFi"], ["bt", "블루투스"]];
let viaFilter = "all", lastStatus = null;
try { viaFilter = localStorage.getItem("eg_via") || "all"; } catch (e) {}

function srcTag(d) {
  const v = d.via || [];
  const t = v.includes("bt") ? "블루투스" : v.includes("dongle") && v.includes("scan") ? "동글+내장"
          : v.includes("dongle") ? "동글" : v.includes("scan") ? "내장" : "";
  return t ? `<span class="src">${t}</span>` : "";
}
function traffic(d) {
  if (d.scan_only) return "통신량 측정 불가 (내장 스캔)";
  return `통신량 ${esc(d.bps_str)}${d.total_bytes ? ` · 누적 <b>${esc(d.total_str)}</b>` : ""}`;
}
function ignoreBtn(d) {
  return d.whitelisted || !d.key ? "" : `<button class="small" data-ignore="${esc(d.key)}">제외</button>`;
}
function metaLine(d) {
  return `${esc(d.kind_label || "")}${d.manuf && d.name ? " · " + esc(d.manuf) : ""}${d.channel ? " · ch " + esc(d.channel) : ""}` +
    ` · …${esc(d.mac_short || "")}${d.random_mac ? " (무작위)" : ""}${d.first_seen_str ? " · 처음 " + esc(d.first_seen_str) : ""}`;
}
// 와이파이(AP) 카드 + 그 아래 연결된 기기
function groupCard(g) {
  const a = g.ap, lv = a.level || "info";
  const onlyScan = (a.via || []).length === 1 && a.via[0] === "scan";
  const kids = g.kids.map(d => `
    <div class="kid ${d.level}">
      <span class="lv ${d.level}">${LV[d.level] || d.level}</span>
      <div class="kt">
        <div class="nm">${esc(d.label)}${srcTag(d)}</div>
        ${(d.reasons || []).length ? `<div class="why">${esc(d.reasons.map(r => r.endsWith("에 연결됨") ? "이 와이파이에 연결됨" : r).join(", "))}</div>` : ""}
        <div class="m">${sigBar(d.signal)} · ${traffic(d)} · …${esc(d.mac_short)}${d.random_mac ? " (무작위)" : ""}</div>
      </div>
      ${ignoreBtn(d)}
    </div>`).join("");
  const empty = onlyScan ? "내장 와이파이 스캔으로는 연결된 기기를 볼 수 없어요 (외장 동글 필요)"
                         : "지금 보이는 연결 기기 없음";
  return `
  <div class="grp${g.ghost ? " ghost" : ""}">
    <div class="dev ${lv}">
      <div class="hd">
        <div class="t"><span class="lv ${lv}">${LV[lv] || lv}</span>${esc(a.label)}${a.hidden ? `<span class="tag">숨김 SSID</span>` : ""}${srcTag(a)}</div>
        ${g.ghost ? "" : ignoreBtn(a)}
      </div>
      ${g.ghost ? `<div class="r muted">기준선 와이파이 (원래 있던 공유기)</div>`
                : `<div class="r why">${esc((a.reasons || []).filter(r => !r.startsWith("연결된 기기")).join(", "))}</div>`}
      <div class="r">${sigBar(a.signal)}${g.ghost ? "" : " · " + traffic(a)}${g.kids.length ? ` · 연결 기기 <b>${g.kids.length}</b>대` : ""}</div>
      ${g.ghost ? "" : `<div class="m">${metaLine(a)}</div>`}
    </div>
    <div class="kids">${kids || `<div class="kid none">${empty}</div>`}</div>
  </div>`;
}
function looseCard(d) {
  return `
    <div class="dev ${d.level}">
      <div class="hd">
        <div class="t"><span class="lv ${d.level}">${LV[d.level] || d.level}</span>${esc(d.label)}${srcTag(d)}</div>
        ${ignoreBtn(d)}
      </div>
      <div class="r why">${esc((d.reasons || []).join(", "))}</div>
      <div class="r">${sigBar(d.signal)} · ${traffic(d)}</div>
      ${d.ap_label ? `<div class="m">연결 대상: ${esc(d.ap_label)}</div>` : ""}
      <div class="m">${metaLine(d)}</div>
    </div>`;
}
function renderDevices(s) {
  const all = s.devices || [];
  const count = k => k === "all" ? all.length : all.filter(d => (d.via || []).includes(k)).length;
  $("viaSeg").innerHTML = VIA.map(([k, t]) =>
    `<button data-via="${k}" class="${viaFilter === k ? "on" : ""}">${t}<span class="n">${count(k)}</span></button>`).join("");
  const devs = viaFilter === "all" ? all : all.filter(d => (d.via || []).includes(viaFilter));
  $("devCount").textContent = `(${devs.length})`;

  const groups = {}, loose = [];
  devs.filter(d => d.kind === "ap").forEach(a => { groups[a.mac.toLowerCase()] = { ap: a, kids: [] }; });
  devs.filter(d => d.kind !== "ap").forEach(d => {
    const m = d.last_bssid;
    if (m && !groups[m] && s.aps && s.aps[m]) groups[m] = { ap: s.aps[m], kids: [], ghost: true };
    if (m && groups[m]) groups[m].kids.push(d); else loose.push(d);
  });
  const glist = Object.values(groups);
  const top = g => Math.max(g.ghost ? 0 : (RANK[g.ap.level] || 0), ...g.kids.map(d => RANK[d.level] || 0));
  glist.sort((x, y) => top(y) - top(x) || y.kids.length - x.kids.length || (y.ap.signal ?? -999) - (x.ap.signal ?? -999));

  let html = "";
  if (glist.length) html += `<h3>와이파이 신호와 연결된 기기 (${glist.length})</h3><div class="groups">${glist.map(groupCard).join("")}</div>`;
  if (loose.length) html += `<h3>연결 안 된 기기 · 블루투스 (${loose.length})</h3><div class="loose">${loose.map(looseCard).join("")}</div>`;
  $("devs").innerHTML = html || `<div class="card muted">표시할 기기가 없어요.</div>`;
}

function render(s) {
  const b = $("banner");
  if (!s.collector_ok) {
    b.className = "banner b-alert";
    b.innerHTML = `<div class="big">수집기 연결 안 됨</div><div class="sub">${esc(s.kismet_err)}</div>`;
  } else if (s.mode === "baseline") {
    b.className = "banner b-base";
    const m = Math.floor(s.baseline_remaining / 60), sec = s.baseline_remaining % 60;
    b.innerHTML = `<div class="big">기준선 측정 중 ${m}:${String(sec).padStart(2,"0")}</div><div class="sub">교실을 비워 둔 상태로 기다려 주세요 · 등록 ${s.whitelist_count}개</div>`;
  } else if (s.mode === "monitoring") {
    const o = s.overall;
    b.className = "banner " + (o === "alert" ? "b-alert" : o === "warn" ? "b-warn" : "b-ok");
    const big = o === "alert" ? `경고 ${s.counts.alert}건` : o === "warn" ? `주의 ${s.counts.warn}건` : "이상 없음";
    b.innerHTML = `<div class="big">${big}</div><div class="sub">감시 중 · ${esc(s.session_started || "")} 시작 · 기준선 ${s.whitelist_count}개</div>`;
  } else {
    b.className = "banner b-idle";
    b.innerHTML = `<div class="big">대기 중</div><div class="sub">기준선 ${s.whitelist_count}개 등록됨 · 주변 기기 ${s.visible_count}개 보임</div>`;
  }

  $("modeChip").textContent = { idle: "대기", baseline: "기준선 측정", monitoring: "감시 중" }[s.mode] || s.mode;
  $("clock").textContent = s.server_time;
  const SRC = { WiFi: "WiFi 동글", Bluetooth: "블루투스", "내장WiFi": "내장 WiFi 스캔" };
  $("srcChips").innerHTML = (s.kismet_ok ? "" : `<span class="chip off" title="${esc(s.kismet_err)}">Kismet 꺼짐</span> `) +
    (s.sources || []).map(x =>
    `<span class="chip ${x.running ? "on" : "off"}" title="${esc(x.error)}">${esc(SRC[x.name] || x.name)} ${x.running ? "수신 중" : "꺼짐"}</span>`).join(" ");

  $("hint").textContent = s.mode === "idle" && s.whitelist_count === 0
    ? "시험 전에 빈 교실에서 기준선을 먼저 측정하세요. 그래야 원래 있던 공유기·기기를 경보에서 뺄 수 있어요." : "";

  if (!settingsLoaded) {
    $("rssi").value = s.settings.rssi_threshold; $("rssiVal").textContent = s.settings.rssi_threshold;
    $("dthr").value = s.settings.data_threshold_bps; settingsLoaded = true;
  }

  lastStatus = s;
  renderDevices(s);

  $("events").innerHTML = s.events.length ? s.events.map(e =>
    `<div class="ev ${e.level}"><span class="tm">${esc(e.time_str)}</span>${esc(e.text)}</div>`).join("") : `<span class="muted">아직 기록이 없어요.</span>`;

  if (s.events.length) {
    const newest = s.events[0].id;
    if (lastEventId !== null && newest > lastEventId && $("sound").checked) {
      if (s.events.some(e => e.id > lastEventId && e.level === "alert")) beep();
    }
    lastEventId = newest;
  }
}

async function refresh() {
  try { render(await api("/api/status" + ($("showAll").checked ? "?all=1" : ""))); }
  catch (e) { $("banner").className = "banner b-alert"; $("banner").innerHTML = `<div class="big">감시기에 연결 안 됨</div><div class="sub">${esc(e.message)}</div>`; }
}

$("devs").addEventListener("click", async (ev) => {
  const k = ev.target.getAttribute("data-ignore");
  if (k && confirm("이 기기를 경보에서 제외할까요? (감독관이 확인한 기기만)")) { await api("/api/ignore", { key: k }); refresh(); }
});
$("btnBase").onclick = async () => {
  if (confirm("기준선을 새로 측정할까요? 기존 기준선은 지워져요.\n학생이 입실하기 전, 빈 교실에서 해 주세요.")) {
    await api("/api/baseline", { minutes: Number($("baseMin").value) }); refresh(); }
};
$("btnStart").onclick = async () => { await api("/api/monitor/start", {}); refresh(); };
$("btnStop").onclick = async () => { if (confirm("감시를 종료할까요?")) { await api("/api/monitor/stop", {}); refresh(); } };
$("rssi").oninput = () => { $("rssiVal").textContent = $("rssi").value; };
$("btnSave").onclick = async () => {
  await api("/api/settings", { rssi_threshold: Number($("rssi").value), data_threshold_bps: Number($("dthr").value) });
  alert("저장했어요."); refresh();
};
$("btnClearWL").onclick = async () => { if (confirm("기준선을 초기화할까요?")) { await api("/api/whitelist/clear", {}); refresh(); } };
$("btnDelLogs").onclick = async () => {
  if (confirm("저장된 감시 기록 파일을 전부 삭제할까요? 되돌릴 수 없어요.")) {
    const r = await api("/api/sessions/delete", {}); alert(`${r.deleted}개 파일 삭제`); refresh(); }
};
$("sound").onchange = () => { if ($("sound").checked) beep(); };
$("showAll").onchange = refresh;
$("viaSeg").addEventListener("click", (ev) => {
  const b = ev.target.closest("button[data-via]");
  if (!b) return;
  viaFilter = b.getAttribute("data-via");
  try { localStorage.setItem("eg_via", viaFilter); } catch (e) {}
  if (lastStatus) renderDevices(lastStatus);
});

refresh();
setInterval(refresh, 2000);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="시험 무선 감시기")
    ap.add_argument("--config", default="/etc/exam-guard/config.json")
    args = ap.parse_args()

    cfg = load_config(args.config)
    os.makedirs(cfg["data_dir"], exist_ok=True)
    guard = Guard(cfg)

    t = threading.Thread(target=guard.poll_forever, daemon=True)
    t.start()
    if guard.scanner:
        threading.Thread(target=guard.scanner.run, daemon=True).start()

    server = ThreadingHTTPServer((cfg["listen"], int(cfg["port"])), make_handler(guard, cfg))
    print(f"[시작] 감독관 화면: http://{cfg['listen']}:{cfg['port']}/  (Kismet: {cfg['kismet_url']})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
