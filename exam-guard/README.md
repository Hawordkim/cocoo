# Exam Guard: 시험 무선 감시기

시험 중 교실 안에 **원래 없던 무선 신호**(핫스팟, 숨김 SSID 와이파이, 블루투스 이어폰·스마트안경 등)가
나타나면 감독관 휴대폰 화면에 바로 알려 주는 도구입니다.
Armbian 보드 한 대와 USB 와이파이 동글로 동작합니다.

- 시험 전 **빈 교실 기준선**을 재고, 시험 중에는 그 기준선에 없던 기기만 골라 보여 줍니다.
- 패킷 **내용은 수집·저장하지 않습니다.** 기기 주소, 신호 세기, 기기 이름, 통신량(바이트 수) 같은 메타데이터만 씁니다.
- 별도 앱 없이 같은 네트워크의 폰·태블릿 브라우저로 확인합니다.
- 보드에 모니터를 연결하면 전원을 켜는 것만으로 감시 화면이 전체 화면으로 뜹니다.

## 탐지하는 것

| 단계 | 상황 |
|---|---|
| **경고** | 교실 안 핫스팟/AP, 숨김 SSID 핫스팟, 그 핫스팟에 연결된 기기, 데이터 송수신, 의심 기기 이름(Ray-Ban, Meta, buds, watch 등) |
| **주의** | 기준선에 없던 새 기기, 약한 신호의 숨김 SSID 와이파이 |
| **참고** | 약한 신호(교실 밖으로 추정) |
| **기준선** | 빈 교실에서 이미 있던 기기 (학교 공유기, TV 등) |

숨김 SSID 와이파이는 이름 없이도 탐지됩니다. 누군가 그 와이파이에 접속하는 순간 실제 이름이 드러나면 기록에 남깁니다.

## 준비물

- Armbian 보드 (Debian 12 bookworm / 13 trixie, **Minimal 이미지면 충분**). KICKPI K2B V2.2 DDR3(Allwinner H618)에서 사용 중
  - K2B V2.2 DDR3용 이미지: https://armbian.com/boards/kickpi-k2b-v2
- **MediaTek MT7612U USB 와이파이 동글**: 꽂고 `lsusb`에 `0e8d:7612`가 보이면 맞습니다
  - 동글이 없으면 보드 내장 블루투스와 내장 와이파이 스캔만으로 동작합니다
- 보드 내장 블루투스
- 안정적인 전원 (5V 3A 권장, 동글이 전력을 꽤 씁니다)

## 설치

보드에 SSH로 접속해서:

```bash
sudo apt-get update && sudo apt-get install -y wget
cd ~ && wget -qO- https://github.com/Hawordkim/cocoo/archive/refs/heads/main.tar.gz | tar xz
sudo bash ~/cocoo-main/exam-guard/install.sh
```

모니터 없이 폰으로만 볼 거라면 마지막 줄을 이렇게 바꾸세요 (데스크톱을 설치하지 않음):

```bash
sudo bash ~/cocoo-main/exam-guard/install.sh --no-gui
```

설치가 끝나면 아래 정보가 출력됩니다.

```
감독관 화면 : http://보드IP:8080/
아이디      : teacher
비밀번호    : (숫자 8자리, 설치 때 자동 생성)
```

설치 스크립트가 하는 일:

1. Kismet 공식 저장소에서 Kismet 설치 (와이파이·블루투스 수집용)
2. MT7612U 동글을 항상 `wlmon0`이라는 이름으로 고정 (udev 규칙)
3. Kismet 설정: 2.4GHz 1~13번 채널과 5GHz 주요 채널(80MHz 폭) 순회, **로그 파일 저장 끔**, 보드 안(127.0.0.1)에서만 접속 허용
4. 전용 사용자(`examguard`)로 서비스 두 개(`exam-kismet`, `exam-guard`) 등록, 부팅 시 자동 실행
5. (기본) 모니터 화면: Xfce 데스크톱, 한글 글꼴, Chromium 설치 → 자동 로그인 → 감시 화면 전체 화면 실행
   - 자동 로그인 사용자는 `sudo`를 실행한 계정입니다 (Armbian 첫 부팅 때 만든 계정)
   - 화면 보호기·절전이 꺼져서 시험 중에 화면이 꺼지지 않습니다
   - 처음 설치한 뒤에는 `sudo reboot`로 한 번 재부팅하는 것을 추천합니다

## 업데이트

설치와 같은 명령을 다시 실행하면 됩니다. 비밀번호, 기준선, 설정은 그대로 남습니다.

```bash
cd ~ && rm -rf cocoo-main && wget -qO- https://github.com/Hawordkim/cocoo/archive/refs/heads/main.tar.gz | tar xz
sudo bash ~/cocoo-main/exam-guard/install.sh
```

## 사용 방법

1. **학생 입실 전**, 빈 교실에서 감독관 화면을 열고 **「빈 교실 기준선 측정」**을 누릅니다 (1~5분).
   - 감독관 폰이 교실에 있으면 이때 함께 기준선에 들어갑니다.
2. 학생 입실 후 **「감시 시작」**을 누릅니다.
3. 경고가 뜨면 카드에 이유(핫스팟, 연결된 기기, 데이터 송수신 등)와 신호 세기가 표시됩니다.
   - 「알림음」을 켜 두면 새 경고 때 소리와 진동이 울립니다.
   - 확인 결과 문제없는 기기는 **「제외」**를 누르면 기준선에 추가됩니다.
4. 시험이 끝나면 **「감시 종료」**를 누릅니다. 「설정 · 기록」에서 CSV로 저장하거나 기록을 지울 수 있습니다.

### 보드 모니터로 볼 때

- 전원을 켜면 자동 로그인 후 감시 화면이 전체 화면으로 열립니다. 보드 자기 화면에서는 비밀번호를 묻지 않습니다.
- `F11`로 전체 화면을 끄고 켤 수 있고, 창을 닫았다면 메뉴 → **시험 무선 감시 화면**으로 다시 엽니다.
- 큰 화면에서는 기기 카드가 여러 줄로 나뉘어 한눈에 보입니다.

신호 세기 기준(기본 -67 dBm)과 데이터 기준은 화면의 「설정 · 기록」에서 바로 바꿀 수 있습니다.
교실 크기에 맞게 조정하세요. 값이 -60처럼 0에 가까울수록 가까운 기기만 잡습니다.

## 설정 파일

`/etc/exam-guard/config.json`을 고친 뒤 `sudo systemctl restart exam-guard`를 실행합니다.

| 키 | 기본값 | 설명 |
|---|---|---|
| `dashboard_pass` | 설치 때 생성 | 감독관 화면 비밀번호 |
| `port` | `8080` | 감독관 화면 포트 |
| `local_no_auth` | `true` | 보드 자기 화면(127.0.0.1)에서는 비밀번호 생략. `false`면 항상 비밀번호 |
| `rssi_threshold` | `-67` | 이보다 강한 신호만 교실 안으로 판단 (dBm) |
| `data_threshold_bps` | `1500` | 이 이상 오가면 「데이터 송수신」 경고 (바이트/초) |
| `data_total_threshold` | `20000` | 감시 시작 후 누적으로 이만큼 오가면 「데이터 누적」 경고 (바이트) |
| `wifi_scan_iface` | `"auto"` | 내장 와이파이 스캔: `"auto"`, 인터페이스 이름(예: `"wlan0"`), `"off"` |
| `suspicious_keywords` | 목록 | 기기 이름에 이 단어가 있으면 경고 |

## 상태 확인과 문제 해결

```bash
systemctl status exam-kismet exam-guard --no-pager
iw dev wlmon0 info                        # 동글이 wlmon0으로 잡혔는지
journalctl -u exam-kismet -n 60 --no-pager   # 수집기(Kismet) 로그
journalctl -u exam-guard -n 30 --no-pager    # 감독관 화면 로그
```

- 화면 위쪽에 「WiFi 동글 수신 중」이 안 뜨면: `lsusb | grep 0e8d`로 동글이 보이는지, 전원이 충분한지 확인하세요.
- `lsusb`에 **`0e8d:2870`** 이 보이면 동글이 「윈도우 드라이버 CD」 모드로 잡힌 것입니다.
  설치 스크립트가 넣은 규칙이 꽂을 때마다 자동으로 와이파이 모드(`0e8d:7612`)로 바꿔 줍니다.
  수동으로 바꾸려면 `sudo eject /dev/sr0` (또는 `sudo usb_modeswitch -K -v 0e8d -p 2870`).
- 「수집기 연결 안 됨」이 뜨면: `exam-kismet` 로그를 확인하세요.

## 삭제

```bash
sudo systemctl disable --now exam-guard exam-kismet
sudo rm -f /etc/systemd/system/exam-guard.service /etc/systemd/system/exam-kismet.service \
           /etc/udev/rules.d/70-exam-guard-wifi.rules /etc/NetworkManager/conf.d/90-exam-guard.conf \
           /etc/xdg/autostart/exam-guard-screen.desktop /usr/share/applications/exam-guard-screen.desktop \
           /etc/lightdm/lightdm.conf.d/50-exam-guard.conf /opt/exam-guard/cd-eject.sh
sudo rm -rf /opt/exam-guard /etc/exam-guard /var/lib/exam-guard
sudo userdel examguard
sudo systemctl daemon-reload
# Kismet까지 지우려면:
sudo apt-get purge -y kismet-core kismet-capture-linux-wifi kismet-capture-linux-bluetooth
sudo rm -f /etc/apt/sources.list.d/kismet.list /usr/share/keyrings/kismet-archive-keyring.gpg /etc/kismet/kismet_site.conf
```

## 한계

- 탐지 결과는 **의심 신호**이지 부정행위의 증거가 아닙니다. 반드시 감독관이 직접 확인하세요.
- 휴대폰이 와이파이 없이 **LTE/5G 데이터만** 쓰면 보이지 않습니다.
- 인터넷 없이 기기 안에서만 도는 AI나 저장된 자료는 보이지 않습니다.
- 휴대폰의 **무작위 MAC 주소** 때문에 같은 기기가 다른 기기처럼 보일 수 있습니다.
- 센서가 한 대라 위치는 신호 세기로 짐작할 뿐, 어느 자리인지는 알 수 없습니다.
- 동글 하나가 채널을 돌아가며 듣기 때문에 아주 짧은 통신은 놓칠 수 있고, 순간 통신량(B/s)은 실제보다 작게 잡힙니다.
  그래서 화면에 **누적 통신량**을 함께 보여 주고, 누적량으로도 경고합니다.
- MT7612U는 2.4/5GHz만 받습니다. **6GHz** 핫스팟(일부 최신 폰)은 보이지 않습니다.
- 숨김 SSID의 실제 이름은 감시 중에 누군가 새로 접속할 때만 드러납니다.

## 개인정보와 운영 안내

- 패킷 내용(메시지, 웹 주소 등)은 수집하지 않습니다. Kismet의 패킷 로그 저장도 꺼져 있습니다.
- 감시 기록은 보드 안 `/var/lib/exam-guard/sessions/`에만 저장되며, 화면에서 언제든 지울 수 있습니다.
- 전파를 막는 기능(재밍)은 없습니다.
- 사용 전 학교 규정과 학생·학부모 안내·동의 절차를 따르세요.

## 파일

| 파일 | 설명 |
|---|---|
| `install.sh` | 설치·업데이트 스크립트 |
| `exam_guard.py` | 감시 서버와 감독관 화면 (Python 표준 라이브러리만 사용) |

설치하면 보드에 모니터용 실행기 `/opt/exam-guard/screen.sh`가 추가로 만들어집니다.
