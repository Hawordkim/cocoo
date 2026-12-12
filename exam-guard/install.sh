#!/usr/bin/env bash
# 시험 무선 감시기 (Exam Guard) 설치 스크립트
# 사용법: sudo bash install.sh
#   exam_guard.py가 같은 폴더에 있으면 그걸 쓰고, 없으면 GitHub에서 받아요.
#   저장소: https://github.com/Hawordkim/cocoo/tree/main/exam-guard
set -euo pipefail

APP_USER="examguard"
APP_HOME="/var/lib/exam-guard"
APP_DIR="/opt/exam-guard"
CONF_DIR="/etc/exam-guard"
CONF="$CONF_DIR/config.json"
WIFI_IF="wlmon0"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"
RAW_BASE="${EXAM_GUARD_RAW:-https://raw.githubusercontent.com/Hawordkim/cocoo/main/exam-guard}"

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m[주의] %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[오류] %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "sudo bash install.sh 로 실행해 주세요."

. /etc/os-release
CODENAME="${VERSION_CODENAME:-}"
case "$CODENAME" in
  trixie|bookworm) ;;
  *) die "Debian 13(trixie) 또는 12(bookworm)에서만 테스트했어요. 현재: ${CODENAME:-알 수 없음}" ;;
esac

# ---------------------------------------------------------------------------
say "1/8 기본 패키지 설치"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  python3 bluez rfkill iw wget gnupg ca-certificates >/dev/null

APP_SRC="$SRC_DIR/exam_guard.py"
if [ ! -f "$APP_SRC" ]; then
  say "exam_guard.py 내려받기 (GitHub)"
  APP_SRC="$(mktemp)"
  trap 'rm -f "$APP_SRC"' EXIT
  wget -qO "$APP_SRC" "$RAW_BASE/exam_guard.py" \
    || die "exam_guard.py를 받지 못했어요: $RAW_BASE/exam_guard.py"
  python3 -c 'import ast,sys; ast.parse(open(sys.argv[1],encoding="utf-8").read())' "$APP_SRC" 2>/dev/null \
    || die "받은 exam_guard.py가 올바른 파이썬 파일이 아니에요."
fi

# ---------------------------------------------------------------------------
say "2/8 Kismet 공식 저장소 추가 및 설치 ($CODENAME)"
KEYRING=/usr/share/keyrings/kismet-archive-keyring.gpg
rm -f "$KEYRING"
wget -qO - https://www.kismetwireless.net/repos/kismet-release.gpg.key \
  | gpg --dearmor > "$KEYRING"
echo "deb [signed-by=$KEYRING] https://www.kismetwireless.net/repos/apt/release/$CODENAME $CODENAME main" \
  > /etc/apt/sources.list.d/kismet.list
apt-get update -qq
# 수집 도구를 setuid로 설치 (Kismet 서버는 root가 아닌 전용 사용자로 실행)
echo "kismet-capture-common kismet-capture-common/install-setuid boolean true" | debconf-set-selections || true
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  kismet-core kismet-capture-linux-wifi kismet-capture-linux-bluetooth >/dev/null
KISMET_BIN="$(command -v kismet)" || die "kismet 설치에 실패했어요."

# setuid 설정을 확실히 적용 (설치 질문 이름이 바뀌었을 때 대비)
groupadd -f kismet
for cap in /usr/bin/kismet_cap_linux_wifi /usr/bin/kismet_cap_linux_bluetooth; do
  if [ -f "$cap" ]; then
    chown root:kismet "$cap"
    chmod 4750 "$cap"
  else
    warn "$cap 이 없어요. 해당 수집 기능은 동작하지 않을 수 있어요."
  fi
done

# ---------------------------------------------------------------------------
say "3/8 전용 사용자 ($APP_USER) 준비"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_HOME" --create-home --shell /usr/sbin/nologin "$APP_USER"
fi
usermod -aG kismet "$APP_USER"
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$APP_HOME" "$APP_HOME/sessions" "$APP_HOME/.kismet"

# ---------------------------------------------------------------------------
say "4/8 MT7612U 동글 이름을 $WIFI_IF 로 고정"
cat > /etc/udev/rules.d/70-exam-guard-wifi.rules <<EOF
# MediaTek MT7612U(mt76x2u) USB 와이파이 동글을 항상 $WIFI_IF 이름으로
SUBSYSTEM=="net", ACTION=="add", DRIVERS=="mt76x2u", NAME="$WIFI_IF"
EOF
udevadm control --reload
# 지금 꽂혀 있으면 바로 이름 변경
for n in /sys/class/net/*; do
  ifname="$(basename "$n")"
  drv="$(basename "$(readlink -f "$n/device/driver" 2>/dev/null)" 2>/dev/null || true)"
  if [ "$drv" = "mt76x2u" ] && [ "$ifname" != "$WIFI_IF" ]; then
    ip link set "$ifname" down || true
    ip link set "$ifname" name "$WIFI_IF" && echo "  $ifname → $WIFI_IF"
  fi
done
if [ -e "/sys/class/net/$WIFI_IF" ]; then
  echo "  동글 인식됨: $WIFI_IF"
else
  warn "MT7612U 동글이 아직 안 보여요. 꽂으면 자동으로 $WIFI_IF 로 잡히고 Kismet이 재시도해요."
fi

# ---------------------------------------------------------------------------
say "5/8 설정 파일 ($CONF)"
install -d -m 750 -o root -g "$APP_USER" "$CONF_DIR"
if [ -f "$CONF" ]; then
  echo "  기존 설정을 유지해요."
else
  python3 - "$CONF" "$APP_HOME" <<'PY'
import json, secrets, string, sys
path, home = sys.argv[1], sys.argv[2]
cfg = {
    "kismet_url": "http://127.0.0.1:2501",
    "kismet_user": "examguard",
    "kismet_pass": secrets.token_urlsafe(18),
    "listen": "0.0.0.0",
    "port": 8080,
    "dashboard_user": "teacher",
    "dashboard_pass": "".join(secrets.choice(string.digits) for _ in range(8)),
    "data_dir": home,
    "poll_sec": 2,
    "window_sec": 30,
    "rssi_threshold": -67,
    "data_threshold_bps": 1500,
}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
PY
fi
chown root:"$APP_USER" "$CONF"
chmod 640 "$CONF"

read_conf() { python3 -c "import json,sys;print(json.load(open('$CONF'))['$1'])"; }
K_USER="$(read_conf kismet_user)"
K_PASS="$(read_conf kismet_pass)"
D_USER="$(read_conf dashboard_user)"
D_PASS="$(read_conf dashboard_pass)"
D_PORT="$(read_conf port)"

# ---------------------------------------------------------------------------
say "6/8 Kismet 설정 (로그 파일 저장 끔, 수집원 지정)"
SITE=/etc/kismet/kismet_site.conf
if [ -f "$SITE" ] && ! grep -q "Exam Guard" "$SITE"; then
  cp "$SITE" "$SITE.bak.$(date +%Y%m%d%H%M%S)"
fi
cat > "$SITE" <<EOF
# Exam Guard용 Kismet 설정 (install.sh가 생성)
server_name=ExamGuard
# 웹/API는 보드 안에서만 접근 (감독관 화면은 exam-guard가 제공)
httpd_bind_address=127.0.0.1
httpd_port=2501
# 패킷·기기 로그 파일을 남기지 않음 (통신 내용 저장 안 함)
enable_logging=false
# MT7612U 동글: 2.4GHz 전 채널(1~13) + 5GHz 핫스팟 주요 채널을 돌아가며 수신
source=$WIFI_IF:name=WiFi,retry=true,channels="1,2,3,4,5,6,7,8,9,10,11,12,13,36,40,44,48,149,153,157,161,165"
# 보드 내장 블루투스
source=hci0:name=Bluetooth,type=linuxbluetooth,retry=true
EOF

cat > "$APP_HOME/.kismet/kismet_httpd.conf" <<EOF
httpd_username=$K_USER
httpd_password=$K_PASS
EOF
chown "$APP_USER":"$APP_USER" "$APP_HOME/.kismet/kismet_httpd.conf"
chmod 600 "$APP_HOME/.kismet/kismet_httpd.conf"

# ---------------------------------------------------------------------------
say "7/8 감시 앱 설치 ($APP_DIR)"
install -d -m 755 "$APP_DIR"
install -m 755 "$APP_SRC" "$APP_DIR/exam_guard.py"

# ---------------------------------------------------------------------------
say "8/8 서비스 등록 및 시작"
cat > /etc/systemd/system/exam-kismet.service <<EOF
[Unit]
Description=Exam Guard - Kismet 무선 신호 수집기
After=network-online.target bluetooth.target
Wants=network-online.target

[Service]
User=$APP_USER
Group=$APP_USER
SupplementaryGroups=kismet
WorkingDirectory=$APP_HOME
Environment=HOME=$APP_HOME
ExecStartPre=+/usr/sbin/rfkill unblock all
ExecStart=$KISMET_BIN
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/exam-guard.service <<EOF
[Unit]
Description=Exam Guard - 감독관 화면
After=exam-kismet.service
Wants=exam-kismet.service

[Service]
User=$APP_USER
Group=$APP_USER
# 내장 와이파이 일반 스캔(iw scan)에 필요한 권한만 준다
AmbientCapabilities=CAP_NET_ADMIN
CapabilityBoundingSet=CAP_NET_ADMIN
ExecStartPre=-+/usr/sbin/rfkill unblock wifi
ExecStart=/usr/bin/python3 $APP_DIR/exam_guard.py --config $CONF
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable exam-kismet.service exam-guard.service
# 다시 실행해도(업데이트) 새 설정이 반영되도록 재시작
systemctl restart exam-kismet.service
sleep 3
systemctl restart exam-guard.service

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"

# 와이파이 장치 현황 (모니터 모드 가능 여부)
WIFI_REPORT=""
for d in /sys/class/net/*; do
  [ -e "$d/phy80211" ] || continue
  n="$(basename "$d")"
  phy="$(basename "$(readlink -f "$d/phy80211")")"
  drv="$(basename "$(readlink -f "$d/device/driver" 2>/dev/null || echo '?')")"
  if iw phy "$phy" info 2>/dev/null | grep -qE '^[[:space:]]+\* monitor$'; then mon="가능"; else mon="불가"; fi
  if [ "$n" = "$WIFI_IF" ]; then role="동글 → Kismet 정밀 감시"; else role="내장 → 핫스팟 스캔"; fi
  WIFI_REPORT="$WIFI_REPORT
   - $n ($drv) 모니터 모드 $mon · $role"
done
[ -n "$WIFI_REPORT" ] || WIFI_REPORT="
   - 와이파이 장치 없음"
[ -e "/sys/class/net/$WIFI_IF" ] || WIFI_REPORT="$WIFI_REPORT
   * 동글(MT7612U)이 아직 없어요. 지금은 블루투스 + 내장 와이파이 스캔으로 동작해요."

cat <<EOF

────────────────────────────────────────────
 설치 완료!

 감독관 화면 : http://${IP:-보드IP}:$D_PORT/
 아이디      : $D_USER
 비밀번호    : $D_PASS
   (바꾸려면 $CONF 의 dashboard_pass 수정 후
    sudo systemctl restart exam-guard)

 와이파이 장치:$WIFI_REPORT

 상태 확인   : systemctl status exam-kismet exam-guard
 수집기 로그 : journalctl -u exam-kismet -n 50 --no-pager
 화면 로그   : journalctl -u exam-guard -n 50 --no-pager
────────────────────────────────────────────
EOF
