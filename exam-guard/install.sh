#!/usr/bin/env bash
# 시험 무선 감시기 (Exam Guard) 설치 스크립트
# 사용법: sudo bash install.sh            (모니터용 화면까지 설치)
#         sudo bash install.sh --no-gui   (화면 없이 서버만, 폰으로만 볼 때)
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

# apt 출력은 화면 대신 기록 파일로 보내고, 실패하면 고쳐 본 뒤 다시 시도한다
APT_LOG=/var/log/exam-guard-install.log
apt_run() {
  DEBIAN_FRONTEND=noninteractive apt-get -y \
    -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
    "$@" >>"$APT_LOG" 2>&1
}
apt_repair() {
  # 중간에 끊긴 설치(반쯤 설치된 패키지, 깨진 의존성)를 마저 정리
  DEBIAN_FRONTEND=noninteractive dpkg --configure -a >>"$APT_LOG" 2>&1 || true
  apt_run -f install && return 0
  # 받아 둔 패키지 파일(.deb)이 깨졌을 수 있으니 지우고 새로 받아서 다시 정리
  apt-get clean >>"$APT_LOG" 2>&1 || true
  apt_run -f install || true
}
run_log() {
  # 이번 실행에서 쓴 기록만 (지난 실행의 오류는 빼고)
  local start
  start="$(grep -n '^===== ' "$APT_LOG" 2>/dev/null | tail -n 1 | cut -d: -f1)"
  sed -n "${start:-1},\$p" "$APT_LOG"
}
show_apt_error() {
  printf '\n----- 설치 기록에서 찾은 오류 (%s) -----\n' "$APT_LOG" >&2
  run_log | grep -E '^E:|^W:|dpkg: |error|오류|No space left' | tail -n 15 >&2 || true
  printf -- '----- 마지막 15줄 -----\n' >&2
  run_log | tail -n 15 >&2
  printf -- '----------------------------------------------\n' >&2
  if run_log | grep -qiE 'compressed data is corrupt|lzma error|unexpected end of file|Hash Sum mismatch|Input/output error'; then
    warn "내려받은 파일이 SD카드에서 깨진 흔적이 있어요. SD카드가 불량이거나 전원이 불안정할 수 있어요."
    warn "전원은 5V 3A 어댑터를 쓰고, 'sudo dmesg | grep -iE \"mmc|i/o error\"'에 오류가 있는지 확인해 보세요."
  fi
}
apt_install() {
  apt_run install "$@" && return 0
  warn "패키지 설치가 꼬였어요. 자동으로 정리한 뒤 한 번 더 시도할게요."
  apt_repair
  apt_run install "$@" && return 0
  show_apt_error
  return 1
}
apt_update() {
  apt_run update && return 0
  show_apt_error
  die "패키지 목록을 받지 못했어요. 인터넷 연결을 확인해 주세요: ping -c 3 deb.debian.org"
}

WITH_GUI=1
for arg in "$@"; do
  case "$arg" in
    --no-gui) WITH_GUI=0 ;;
    --gui)    WITH_GUI=1 ;;
    -h|--help) sed -n '2,6p' "$0"; exit 0 ;;
    *) die "모르는 옵션이에요: $arg  (쓸 수 있는 옵션: --no-gui)" ;;
  esac
done
TOTAL=8; [ "$WITH_GUI" = 1 ] && TOTAL=9

[ "$(id -u)" -eq 0 ] || die "sudo bash install.sh 로 실행해 주세요."

. /etc/os-release
CODENAME="${VERSION_CODENAME:-}"
case "$CODENAME" in
  trixie|bookworm) ;;
  *) die "Debian 13(trixie) 또는 12(bookworm)에서만 테스트했어요. 현재: ${CODENAME:-알 수 없음}" ;;
esac

# ---------------------------------------------------------------------------
say "1/$TOTAL 기본 패키지 설치"
printf '===== %s install.sh =====\n' "$(date '+%F %T')" >>"$APT_LOG"
apt_repair   # 지난번 설치가 중간에 끊겼다면 먼저 정리
apt_update
apt_install python3 bluez rfkill iw wget gnupg ca-certificates \
  usb-modeswitch usb-modeswitch-data eject \
  || die "기본 패키지 설치에 실패했어요. 위 오류를 보내 주세요."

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
say "2/$TOTAL Kismet 공식 저장소 추가 및 설치 ($CODENAME)"
KEYRING=/usr/share/keyrings/kismet-archive-keyring.gpg
rm -f "$KEYRING"
wget -qO - https://www.kismetwireless.net/repos/kismet-release.gpg.key \
  | gpg --dearmor > "$KEYRING"
echo "deb [signed-by=$KEYRING] https://www.kismetwireless.net/repos/apt/release/$CODENAME $CODENAME main" \
  > /etc/apt/sources.list.d/kismet.list
apt_update
# 수집 도구를 setuid로 설치 (Kismet 서버는 root가 아닌 전용 사용자로 실행)
echo "kismet-capture-common kismet-capture-common/install-setuid boolean true" | debconf-set-selections || true
apt_install kismet-core kismet-capture-linux-wifi kismet-capture-linux-bluetooth \
  || die "Kismet 설치에 실패했어요. 위 오류를 보내 주세요."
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
say "3/$TOTAL 전용 사용자 ($APP_USER) 준비"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_HOME" --create-home --shell /usr/sbin/nologin "$APP_USER"
fi
usermod -aG kismet "$APP_USER"
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$APP_HOME" "$APP_HOME/sessions" "$APP_HOME/.kismet"

# ---------------------------------------------------------------------------
say "4/$TOTAL MT7612U 동글 준비 (드라이버 CD 모드 전환, 이름을 $WIFI_IF 로 고정)"
install -d -m 755 "$APP_DIR"
# 일부 MT7612U 동글은 처음에 윈도우 드라이버 CD(0e8d:2870)로 잡힌다.
# CD를 꺼내면(eject) 와이파이 모드(0e8d:7612)로 바뀐다. usb-modeswitch가 못 할 때를 대비한 예비 수단.
cat > "$APP_DIR/cd-eject.sh" <<'EOF'
#!/bin/sh
# MediaTek 와이파이 동글이 드라이버 CD 모드(USB ID 0e8d:2870)로 잡혔을 때
# CD를 꺼내 와이파이 모드(0e8d:7612)로 바꾼다. udev가 호출 (install.sh가 생성)
DEV="/dev/${1:?}"
[ -b "$DEV" ] || exit 0
if [ -x /usr/bin/eject ] && /usr/bin/eject "$DEV" 2>/dev/null; then
  exit 0
fi
# eject 명령이 없을 때: 커널 CDROMEJECT(0x5309) 직접 호출
exec /usr/bin/python3 -c 'import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NONBLOCK)
fcntl.ioctl(fd, 0x5309)' "$DEV"
EOF
chmod 755 "$APP_DIR/cd-eject.sh"

cat > /etc/udev/rules.d/70-exam-guard-wifi.rules <<EOF
# 드라이버 CD 모드(0e8d:2870)로 잡히면 꺼내서 와이파이 모드로 전환
ACTION=="add", SUBSYSTEM=="block", KERNEL=="sr[0-9]*", ATTRS{idVendor}=="0e8d", ATTRS{idProduct}=="2870", RUN+="$APP_DIR/cd-eject.sh %k"
# MediaTek MT7612U(mt76x2u) USB 와이파이 동글을 항상 $WIFI_IF 이름으로
SUBSYSTEM=="net", ACTION=="add", DRIVERS=="mt76x2u", NAME="$WIFI_IF"
EOF
udevadm control --reload

# 지금 CD 모드로 꽂혀 있으면 바로 전환
SWITCHED=0
for sr in /sys/block/sr*; do
  [ -e "$sr" ] || continue
  props="$(udevadm info -q property -p "$sr" 2>/dev/null || true)"
  if printf '%s\n' "$props" | grep -qx 'ID_VENDOR_ID=0e8d' && printf '%s\n' "$props" | grep -qx 'ID_MODEL_ID=2870'; then
    echo "  드라이버 CD 모드 동글 발견 → 와이파이 모드로 전환 ($(basename "$sr"))"
    "$APP_DIR/cd-eject.sh" "$(basename "$sr")" || true
    SWITCHED=1
  fi
done
if [ "$SWITCHED" = 0 ] && grep -qsx 2870 /sys/bus/usb/devices/*/idProduct; then
  # CD 장치(sr)가 안 보이면 usb_modeswitch로 직접
  usb_modeswitch -K -v 0e8d -p 2870 >/dev/null 2>&1 && SWITCHED=1 || true
fi
if [ "$SWITCHED" = 1 ]; then
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    [ -e "/sys/class/net/$WIFI_IF" ] && break
    sleep 1
  done
fi
# NetworkManager가 있으면 동글을 관리 대상에서 뺀다 (모니터 모드 유지)
if [ -d /etc/NetworkManager ]; then
  install -d /etc/NetworkManager/conf.d
  cat > /etc/NetworkManager/conf.d/90-exam-guard.conf <<EOF
[keyfile]
unmanaged-devices=interface-name:$WIFI_IF
EOF
  systemctl reload NetworkManager 2>/dev/null || true
fi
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
say "5/$TOTAL 설정 파일 ($CONF)"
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
    "local_no_auth": True,
    "data_dir": home,
    "poll_sec": 2,
    "window_sec": 30,
    "rssi_threshold": -67,
    "data_threshold_bps": 1500,
    "data_total_threshold": 20000,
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
say "6/$TOTAL Kismet 설정 (로그 파일 저장 끔, 수집원 지정)"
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
# 5GHz는 80MHz 폭(VHT80)으로 맞춰야 폰 핫스팟의 넓은 대역 데이터까지 읽을 수 있다
# (20MHz로만 들으면 비콘은 보여도 실제 데이터가 안 잡혀 통신량이 0으로 나옴)
source=$WIFI_IF:name=WiFi,retry=true,channels="1,2,3,4,5,6,7,8,9,10,11,12,13,36VHT80,40VHT80,44VHT80,48VHT80,149VHT80,153VHT80,157VHT80,161VHT80,165"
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
say "7/$TOTAL 감시 앱 설치 ($APP_DIR)"
install -d -m 755 "$APP_DIR"
install -m 755 "$APP_SRC" "$APP_DIR/exam_guard.py"

# ---------------------------------------------------------------------------
say "8/$TOTAL 서비스 등록 및 시작"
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

# ---------------------------------------------------------------------------
GUI_NOTE=""
GUI_OK=0
if [ "$WITH_GUI" = 1 ]; then
  say "9/9 모니터 화면 설치 (Xfce 데스크톱 + 감시 화면 자동 실행, 몇 분 걸려요)"
  GUI_OK=1
  AVAIL_KB="$(df -Pk / | awk 'NR==2 {print $4}')"
  if ! dpkg -s chromium >/dev/null 2>&1 && [ "${AVAIL_KB:-0}" -lt 1200000 ]; then
    warn "SD카드 남은 공간이 $(( ${AVAIL_KB:-0} / 1024 ))MB예요. 화면 설치에는 1.2GB 이상 필요해서 건너뛸게요."
    GUI_OK=0
  elif ! apt_install xserver-xorg x11-xserver-utils dbus-x11 libgl1-mesa-dri \
        lightdm lightdm-gtk-greeter xfce4 xfce4-terminal chromium fonts-noto-cjk; then
    warn "화면(데스크톱) 설치에 실패했어요. 감시 서버는 그대로 돌고 있어서 폰으로 접속하면 쓸 수 있어요."
    GUI_OK=0
  fi
  apt-get clean >/dev/null 2>&1 || true
fi

if [ "$GUI_OK" = 1 ]; then
  # 감시 화면 실행기: 서버가 뜰 때까지 기다렸다가 Chromium 전체 화면으로 연다
  cat > "$APP_DIR/screen.sh" <<'EOF'
#!/bin/sh
# 보드 모니터에 감시 화면을 전체 화면으로 띄운다 (install.sh가 생성)
PORT=__PORT__
URL="http://127.0.0.1:$PORT/"
# 시험 중 화면 보호기·절전으로 꺼지지 않게
xset s off s noblank -dpms 2>/dev/null || true
i=0
while [ "$i" -lt 60 ] && ! python3 -c 'import socket, sys; socket.create_connection(("127.0.0.1", int(sys.argv[1])), 1)' "$PORT" 2>/dev/null; do
  i=$((i + 1)); sleep 2
done
BROWSER="$(command -v chromium || command -v chromium-browser)"
exec "$BROWSER" --app="$URL" --start-fullscreen \
  --user-data-dir="$HOME/.config/exam-guard-screen" \
  --no-first-run --noerrdialogs --disable-session-crashed-bubble \
  --password-store=basic --disable-features=Translate \
  --autoplay-policy=no-user-gesture-required
EOF
  sed -i "s/__PORT__/$D_PORT/" "$APP_DIR/screen.sh"
  chmod 755 "$APP_DIR/screen.sh"

  DESKTOP_ENTRY="[Desktop Entry]
Type=Application
Name=시험 무선 감시 화면
Comment=감독관 화면을 전체 화면으로 엽니다
Exec=$APP_DIR/screen.sh
Icon=network-wireless
Terminal=false
Categories=Network;"
  # 로그인하면 자동 실행 + 메뉴에서 다시 열기
  printf '%s\n' "$DESKTOP_ENTRY" > /etc/xdg/autostart/exam-guard-screen.desktop
  printf '%s\n' "$DESKTOP_ENTRY" > /usr/share/applications/exam-guard-screen.desktop

  # 자동 로그인할 사용자: sudo를 실행한 사용자, 없으면 UID 1000
  GUI_USER="${EXAM_GUARD_GUI_USER:-${SUDO_USER:-}}"
  if [ -z "$GUI_USER" ] || [ "$GUI_USER" = "root" ]; then
    GUI_USER="$(getent passwd 1000 | cut -d: -f1 || true)"
  fi
  install -d /etc/lightdm/lightdm.conf.d
  if [ -n "$GUI_USER" ] && id "$GUI_USER" >/dev/null 2>&1; then
    groupadd -f autologin
    usermod -aG autologin "$GUI_USER"
    cat > /etc/lightdm/lightdm.conf.d/50-exam-guard.conf <<EOF
# Exam Guard: 전원을 켜면 바로 감시 화면이 뜨도록 자동 로그인 (install.sh가 생성)
[Seat:*]
autologin-user=$GUI_USER
autologin-user-timeout=0
autologin-session=xfce
user-session=xfce
EOF
    GUI_NOTE="자동 로그인 사용자 $GUI_USER"
  else
    rm -f /etc/lightdm/lightdm.conf.d/50-exam-guard.conf
    warn "자동 로그인할 사용자를 못 찾았어요. 화면에서 로그인하면 감시 화면이 열려요."
    GUI_NOTE="로그인 후 자동 실행"
  fi

  systemctl set-default graphical.target >/dev/null 2>&1 || true
  systemctl enable lightdm.service >/dev/null 2>&1 || true
  if ! systemctl is-active --quiet lightdm.service; then
    systemctl start lightdm.service || warn "화면(lightdm)을 시작하지 못했어요. 재부팅해 보세요: sudo reboot"
  fi
fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"

GUI_REPORT=""
if [ "$WITH_GUI" = 1 ] && [ "$GUI_OK" = 0 ]; then
  GUI_REPORT="
 보드 모니터 : 화면 설치를 못 했어요 (위 [주의] 참고). 감시는 폰으로 접속해서 쓰면 돼요.
               문제를 해결한 뒤 설치 명령을 다시 실행하면 화면도 설치돼요.
               설치 기록: $APT_LOG"
elif [ "$GUI_OK" = 1 ]; then
  GUI_REPORT="
 보드 모니터 : 켜면 감시 화면이 전체 화면으로 열려요 ($GUI_NOTE)
               F11 = 전체 화면 끄기/켜기
               다시 열기 = 메뉴 > 시험 무선 감시 화면
               보드 화면에서는 비밀번호를 묻지 않아요
               처음 설치했다면 한 번 재부팅을 추천해요: sudo reboot"
fi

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
if [ ! -e "/sys/class/net/$WIFI_IF" ]; then
  if grep -qsx 2870 /sys/bus/usb/devices/*/idProduct; then
    WIFI_REPORT="$WIFI_REPORT
   * 동글이 아직 드라이버 CD 모드(0e8d:2870)예요. 뺐다 다시 꽂거나 재부팅해 보세요."
  else
    WIFI_REPORT="$WIFI_REPORT
   * 동글(MT7612U)이 아직 없어요. 지금은 블루투스 + 내장 와이파이 스캔으로 동작해요."
  fi
fi

cat <<EOF

────────────────────────────────────────────
 설치 완료!

 감독관 화면 : http://${IP:-보드IP}:$D_PORT/
 아이디      : $D_USER
 비밀번호    : $D_PASS
   (바꾸려면 $CONF 의 dashboard_pass 수정 후
    sudo systemctl restart exam-guard)

 와이파이 장치:$WIFI_REPORT
$GUI_REPORT

 상태 확인   : systemctl status exam-kismet exam-guard
 수집기 로그 : journalctl -u exam-kismet -n 50 --no-pager
 화면 로그   : journalctl -u exam-guard -n 50 --no-pager
────────────────────────────────────────────
EOF
