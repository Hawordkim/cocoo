#!/bin/bash
#
# oneshot.sh(로컬 DB → RDS 마이그레이션)와 ami-setup.sh(새 인스턴스 설정·점검)를 순서대로 한 번에 실행
# (Mindglow "Quick Setup WordPress on Ubuntu" + RDS MySQL 8.4 + S3(WP Offload Media) 실습 환경)
#
# 사용법 (둘 중 하나)
#   1) SSH 접속 후 직접 실행 — 필요한 값은 실행 중에 물어봄
#        wget -O setup-all.sh https://github.com/Hawordkim/cocoo/raw/refs/heads/main/setup-all.sh
#        sudo bash setup-all.sh
#      값을 미리 넣어도 됨:  sudo bash setup-all.sh <RDS_admin비밀번호> <RDS_엔드포인트>
#
#   2) 인스턴스를 만들 때 자동 실행 — 고급 세부 정보 → 사용자 데이터에 아래 2줄 입력
#        #!/bin/bash
#        curl -sL https://github.com/Hawordkim/cocoo/raw/refs/heads/main/setup-all.sh | bash -s -- <RDS_admin비밀번호> <RDS_엔드포인트>
#      이미 RDS를 쓰는 AMI라면 값 없이 끝을 "| bash" 로만 써도 됨
#      (실행 결과는 인스턴스 안의 /var/log/cloud-init-output.log 에 남음)
#
# 하는 일
#   1. GitHub에서 최신 oneshot.sh, ami-setup.sh를 내려받음 (실패하면 같은 폴더의 파일 사용)
#   2. wp-config.php의 DB_HOST를 보고 마이그레이션이 필요한지 판단
#        - 이미 RDS 사용 중                → 마이그레이션 건너뜀 (RDS 데이터는 그대로)
#        - 로컬 DB + RDS가 비어 있음        → oneshot.sh로 마이그레이션
#        - 로컬 DB + RDS에 이미 데이터 있음 → 양쪽 글 수를 보여주고 고르게 함
#              1) RDS 데이터 그대로 쓰기 (연결만 바꿈, 추천)
#              2) 로컬 DB 내용으로 RDS 덮어쓰기 (yes 입력해야 진행)
#              3) 아무것도 바꾸지 않기
#          자동 실행 중에는 물어볼 수 없으므로 1)로 처리 — RDS를 덮어쓰지 않음
#   3. ami-setup.sh로 사이트 주소·SSL·S3 이미지 설정과 점검
#

# ===== 설정 =====
REPO_RAW=${REPO_RAW:-https://github.com/Hawordkim/cocoo/raw/refs/heads/main}
WP_DIR=${WP_DIR:-/var/www/html}
WP_CONFIG=${WP_DIR}/wp-config.php
RDS_ADMIN_USER="admin"
# sudo(root)로 실행하면 로컬 DB에는 비밀번호 없이 접속됨 → "-"는 oneshot.sh 인자 자리를 채우는 값
LOCAL_ROOT_PW=${LOCAL_ROOT_PW:--}

# ===== 컬러 및 출력 함수 =====
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

step_header() {
    echo ""
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
    echo -e "${CYAN}  $1${NC}"
    echo -e "${CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
}

ok()   { echo -e "  ${GREEN}✓${NC} $1"; }
fail() { echo -e "  ${RED}✗${NC} $1"; }
warn() { echo -e "  ${YELLOW}!${NC} $1"; }
info() { echo -e "  ${YELLOW}→${NC} $1"; }

# ===== 실행 권한 확인 =====
if [ "$(id -u)" -ne 0 ]; then
    echo "root 권한이 필요합니다. 이렇게 실행하세요: sudo bash $0"
    exit 1
fi

# 사용자 데이터(cloud-init)로 실행될 때는 HOME이 비어 있을 수 있음 (oneshot.sh가 백업 위치로 씀)
if [ -z "${HOME}" ] || [ "${HOME}" = "/" ]; then
    export HOME=/root
fi

# ===== 키보드로 물어볼 수 있는지 (SSH에서 직접 실행 = 가능, 사용자 데이터 = 불가능) =====
INTERACTIVE=false
if ( exec </dev/tty ) 2>/dev/null; then
    INTERACTIVE=true
fi
ask()        { read -r -p "  $1" "$2" </dev/tty; }
ask_secret() { read -r -s -p "  $1" "$2" </dev/tty; echo "" >&2; }

# ===== wp-config.php 위치 확인 =====
if [ ! -f "${WP_CONFIG}" ]; then
    FOUND=$(find /var/www -maxdepth 4 -name wp-config.php 2>/dev/null | head -n 1)
    if [ -n "${FOUND}" ]; then
        WP_CONFIG=${FOUND}
        WP_DIR=$(dirname "${FOUND}")
    else
        echo "wp-config.php를 찾을 수 없습니다. WP_DIR=/경로 bash $0 형식으로 지정하세요."
        exit 1
    fi
fi

# ===== 공통 함수 =====
# define('NAME', '값') 에서 값 꺼내기 (주석 줄은 무시)
get_define() {
    grep -E "^[[:space:]]*define\([[:space:]]*['\"]$1['\"]" "${WP_CONFIG}" | head -n 1 \
        | sed -nE "s/.*['\"]$1['\"][[:space:]]*,[[:space:]]*['\"]([^'\"]*)['\"].*/\1/p"
}

WORK_DIR=$(mktemp -d /tmp/setup-all.XXXXXX)
RDS_ERR=${WORK_DIR}/rds-error.log
trap 'rm -rf "${WORK_DIR}"' EXIT

# 로컬 DB에 SQL 실행 (oneshot.sh와 같은 방식으로 접속)
local_q() {
    mysql -u root -p"${LOCAL_ROOT_PW}" -N -s -e "$1" 2>/dev/null
}

# RDS에 SQL 실행:  rds_q <사용자> <비밀번호> <SQL>
rds_q() {
    timeout 20 mysql -h "${RDS_ADDR}" -P 3306 -u "$1" -p"$2" \
        --ssl-mode=REQUIRED --connect-timeout=8 -N -s -e "$3" 2>"${RDS_ERR}"
}

# RDS 접속 실패 이유를 알기 쉽게 설명
explain_rds_error() {
    local rc=$1 msg
    msg=$(grep -m 1 '^ERROR' "${RDS_ERR}" 2>/dev/null)
    fail "RDS 접속 실패${msg:+ — ${msg}}"
    if grep -q "Access denied" "${RDS_ERR}" 2>/dev/null; then
        info "admin 비밀번호가 틀렸어요"
        info "RDS 콘솔 → 데이터베이스 선택 → 수정 → 새 마스터 암호로 다시 설정할 수 있어요"
    elif grep -q "Unknown MySQL server host" "${RDS_ERR}" 2>/dev/null; then
        info "엔드포인트 주소를 다시 확인하세요 (RDS 콘솔 → 연결 및 보안 → 엔드포인트)"
    elif [ "${rc}" = "124" ] || grep -qE "Can't connect|Lost connection|timed out" "${RDS_ERR}" 2>/dev/null; then
        info "보안 그룹 문제일 가능성이 커요"
        info "이 EC2 인스턴스에 'default' 보안 그룹이 붙어 있는지 확인하세요 (EC2 콘솔 → 작업 → 보안 → 보안 그룹 변경)"
        info "RDS가 '사용 가능' 상태인지도 확인하세요 (일시 중지 상태면 접속 안 됨)"
    fi
}

# 글 수와 가장 최근 글 날짜:  post_stats local|rds  → "글 N개 (가장 최근 글: 날짜)"
post_stats() {
    local sql out n last
    sql="SELECT COUNT(*), IFNULL(MAX(post_date), '-') FROM \`${DB_NAME}\`.\`${TABLE_PREFIX}posts\` WHERE post_type='post' AND post_status='publish';"
    if [ "$1" = local ]; then
        out=$(local_q "${sql}")
    else
        out=$(rds_q "${RDS_ADMIN_USER}" "${RDS_ADMIN_PW}" "${sql}")
    fi
    if [ -z "${out}" ]; then
        echo "확인 불가"
        return
    fi
    n=${out%%$'\t'*}
    last=${out#*$'\t'}
    echo "글 ${n}개 (가장 최근 글: ${last})"
}

# 데이터는 옮기지 않고 wp-config.php의 DB_HOST만 RDS로 바꾸기
connect_only() {
    if [ -z "${DB_USER}" ] || [ -z "${DB_PASS}" ]; then
        fail "wp-config.php에서 DB_USER/DB_PASSWORD를 읽지 못해서 연결을 바꾸지 않았어요"
        return 1
    fi
    info "RDS에 WordPress 계정(${DB_USER})으로 접속되는지 확인..."
    if ! rds_q "${DB_USER}" "${DB_PASS}" "SELECT COUNT(*) FROM \`${DB_NAME}\`.\`${TABLE_PREFIX}options\`;" >/dev/null; then
        fail "RDS에 ${DB_USER} 계정으로 접속할 수 없어서 연결을 바꾸지 않았어요"
        info "이 인스턴스의 wp-config.php 계정 정보가 RDS에 있는 계정과 다른 것 같아요"
        return 1
    fi
    ok "${DB_USER} 계정으로 RDS 접속 OK"

    local backup_dir
    backup_dir=/root/setup-all-backup-$(date +%Y%m%d_%H%M%S)
    local tmp
    mkdir -p "${backup_dir}"
    cp -p "${WP_CONFIG}" "${backup_dir}/wp-config.php.bak"
    ok "백업: ${backup_dir}/wp-config.php.bak"

    tmp=$(mktemp)
    sed -E "s#^([[:space:]]*define\([[:space:]]*['\"]DB_HOST['\"][[:space:]]*,[[:space:]]*)['\"][^'\"]*['\"]#\1'${RDS_ADDR}:3306'#" \
        "${WP_CONFIG}" > "${tmp}"
    if ! grep -q "${RDS_ADDR}:3306" "${tmp}"; then
        fail "wp-config.php의 DB_HOST 줄을 찾지 못했어요 — 직접 바꿔 주세요"
        rm -f "${tmp}"
        return 1
    fi
    if command -v php >/dev/null 2>&1 && ! php -l "${tmp}" >/dev/null 2>&1; then
        fail "수정한 wp-config.php에 문법 오류가 있어 적용하지 않았어요"
        rm -f "${tmp}"
        return 1
    fi
    cat "${tmp}" > "${WP_CONFIG}"   # 원래 소유자/권한 유지
    rm -f "${tmp}"
    ok "DB_HOST → ${RDS_ADDR}:3306 (RDS 데이터는 그대로)"
    return 0
}


########################################
# 1단계: 스크립트 준비
########################################
step_header "[1/4] 스크립트 준비"

SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]:-.}")" 2>/dev/null && pwd)

fetch_script() {
    local name=$1 dest=${WORK_DIR}/$1
    if curl -fsSL -m 30 "${REPO_RAW}/${name}" -o "${dest}" 2>/dev/null \
        && head -n 1 "${dest}" | grep -q '^#!' && bash -n "${dest}" 2>/dev/null; then
        ok "${name} 최신 버전 내려받음"
        return 0
    fi
    if [ -n "${SELF_DIR}" ] && [ -f "${SELF_DIR}/${name}" ] && bash -n "${SELF_DIR}/${name}" 2>/dev/null; then
        cp "${SELF_DIR}/${name}" "${dest}"
        warn "${name}: 내려받기 실패 → 같은 폴더의 파일 사용 (${SELF_DIR}/${name})"
        return 0
    fi
    fail "${name}을(를) 내려받지 못했습니다 — 인터넷 연결 또는 GitHub 주소를 확인하세요"
    return 1
}

fetch_script oneshot.sh   || exit 1
fetch_script ami-setup.sh || exit 1


########################################
# 2단계: 현재 상태 확인
########################################
step_header "[2/4] 현재 상태 확인"

DB_NAME=$(get_define DB_NAME)
DB_USER=$(get_define DB_USER)
DB_PASS=$(get_define DB_PASSWORD)
DB_HOST=$(get_define DB_HOST)
TABLE_PREFIX=$(grep -E '^[[:space:]]*\$table_prefix' "${WP_CONFIG}" | head -n 1 \
    | sed -nE "s/.*=[[:space:]]*['\"]([^'\"]*)['\"].*/\1/p")
TABLE_PREFIX=${TABLE_PREFIX:-wp_}

info "wp-config : ${WP_CONFIG}"
info "DB_NAME   : ${DB_NAME}"
info "DB_HOST   : ${DB_HOST}"

MODE=""        # skip-rds(이미 RDS) | migrate | connect | skip
case "${DB_HOST}" in
    *rds.amazonaws.com*)
        MODE=skip-rds
        ok "이미 RDS를 쓰고 있어요 → 마이그레이션은 건너뜀 (RDS 데이터는 그대로)"
        ;;
    *)
        info "로컬 DB를 쓰고 있어요 → RDS로 옮길 준비"
        ;;
esac


########################################
# 3단계: DB 마이그레이션 (oneshot.sh)
########################################
step_header "[3/4] DB 마이그레이션 (oneshot.sh)"

RESULT=""
if [ "${MODE}" = skip-rds ]; then
    info "건너뜀 — 이미 RDS 사용 중"
    [ "$#" -gt 0 ] && info "입력한 RDS 값은 쓰지 않았어요"
    RESULT="이미 RDS 사용 중 (변경 없음)"
else
    RDS_ADMIN_PW=$1
    RDS_ADDR=$2

    # 순서를 바꿔 넣은 경우 바로잡기 (엔드포인트가 첫 번째에 있으면)
    if [[ "${RDS_ADMIN_PW}" == *rds.amazonaws.com* && "${RDS_ADDR}" != *rds.amazonaws.com* ]]; then
        TMP_SWAP=${RDS_ADMIN_PW}; RDS_ADMIN_PW=${RDS_ADDR}; RDS_ADDR=${TMP_SWAP}
        info "비밀번호와 엔드포인트 순서가 바뀌어 있어서 바로잡았어요"
    fi

    # 값이 없으면 물어보기
    if { [ -z "${RDS_ADDR}" ] || [ -z "${RDS_ADMIN_PW}" ]; } && [ "${INTERACTIVE}" = true ]; then
        info "RDS 정보를 입력해 주세요 (RDS 콘솔 → 데이터베이스 선택 → 연결 및 보안 탭)"
        [ -z "${RDS_ADDR}" ]     && ask "RDS 엔드포인트: " RDS_ADDR
        [ -z "${RDS_ADMIN_PW}" ] && ask_secret "RDS admin 비밀번호 (입력해도 화면에 안 보여요): " RDS_ADMIN_PW
    fi

    # 엔드포인트 정리: 앞뒤 공백, http://, 끝의 / 와 :3306 제거
    RDS_ADDR=$(printf '%s' "${RDS_ADDR}" | sed -E 's#^[[:space:]]+##; s#^[a-zA-Z]+://##; s#[/[:space:]]+$##; s#:[0-9]+$##')

    if [ -z "${RDS_ADDR}" ] || [ -z "${RDS_ADMIN_PW}" ]; then
        warn "RDS 엔드포인트/비밀번호가 없어서 마이그레이션은 건너뜀"
        info "옮기려면: sudo bash setup-all.sh <RDS_admin비밀번호> <RDS_엔드포인트>"
        MODE=skip
        RESULT="로컬 DB 그대로 (RDS 정보 없음)"
    fi

    if [ -z "${MODE}" ]; then
        case "${RDS_ADDR}" in
            *.rds.amazonaws.com) ;;
            *) warn "RDS 엔드포인트 형식(…rds.amazonaws.com)이 아닌 것 같아요: ${RDS_ADDR} — 그대로 진행" ;;
        esac
        info "RDS : ${RDS_ADDR}"

        # 로컬 DB가 꺼져 있으면 켜기 (덤프를 떠야 하므로)
        if command -v systemctl >/dev/null 2>&1 && systemctl cat mysql.service >/dev/null 2>&1 \
            && ! systemctl is-active --quiet mysql; then
            info "로컬 DB(mysql)가 꺼져 있어서 켭니다..."
            if systemctl start mysql; then ok "로컬 DB 켜짐"; else fail "로컬 DB를 켜지 못했어요"; fi
        fi
        if ! local_q "SELECT 1;" >/dev/null; then
            fail "로컬 DB에 접속할 수 없어요"
            info "확인: sudo systemctl status mysql"
            exit 1
        fi
        ok "로컬 DB 접속 OK"

        # RDS 미리 확인 — 이미 데이터가 있으면 덮어쓰기 전에 멈춤
        info "RDS 접속 확인 중..."
        RDS_TABLES=$(rds_q "${RDS_ADMIN_USER}" "${RDS_ADMIN_PW}" \
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='${DB_NAME}';")
        RC=$?
        if [ "${RC}" -ne 0 ]; then
            explain_rds_error "${RC}"
            info "ami-setup.sh는 실행하지 않았어요. 문제를 고친 뒤 다시 실행하면 돼요"
            exit 1
        fi
        ok "RDS 접속 OK"

        if [ "${RDS_TABLES:-0}" -eq 0 ] 2>/dev/null; then
            ok "RDS에 '${DB_NAME}' 데이터가 아직 없음 → 마이그레이션 진행"
            MODE=migrate
        else
            echo ""
            warn "RDS에 이미 WordPress 데이터가 있어요! (테이블 ${RDS_TABLES}개)"
            info "RDS  : $(post_stats rds)"
            info "로컬 : $(post_stats local)"
            info "마이그레이션을 하면 RDS 내용이 로컬 DB 내용으로 통째로 바뀌어요 (RDS에서 쓴 글은 사라짐)"
            echo ""
            if [ "${INTERACTIVE}" = true ]; then
                echo "    1) RDS에 있는 데이터를 그대로 쓰기 — 연결만 바꿈 (추천)"
                echo "    2) 로컬 DB 내용으로 RDS를 덮어쓰기"
                echo "    3) 아무것도 바꾸지 않기"
                while [ -z "${MODE}" ]; do
                    CHOICE=""
                    ask "번호를 고르세요 [1]: " CHOICE
                    case "${CHOICE:-1}" in
                        1) MODE=connect ;;
                        2) CONFIRM=""
                           ask "정말 덮어쓰려면 yes 를 입력하세요: " CONFIRM
                           if [ "${CONFIRM}" = yes ]; then
                               MODE=migrate
                           else
                               info "yes가 아니라서 덮어쓰지 않아요"
                               MODE=skip
                               RESULT="변경 없음 (덮어쓰기 취소)"
                           fi
                           ;;
                        3) MODE=skip; RESULT="변경 없음 (직접 선택)" ;;
                        *) echo "  1, 2, 3 중에서 골라 주세요" ;;
                    esac
                done
            else
                info "자동 실행 중이라 물어볼 수 없어서, RDS를 덮어쓰지 않고 연결만 바꿉니다"
                MODE=connect
            fi
        fi
    fi

    case "${MODE}" in
        migrate)
            echo ""
            info "oneshot.sh 실행..."
            bash "${WORK_DIR}/oneshot.sh" "${LOCAL_ROOT_PW}" "${RDS_ADMIN_PW}" "${RDS_ADDR}"
            RC=$?
            NEW_HOST=$(get_define DB_HOST)
            if [ "${RC}" -ne 0 ] || [[ "${NEW_HOST}" != "${RDS_ADDR}"* ]]; then
                step_header "마이그레이션 실패"
                fail "oneshot.sh가 중간에 멈췄어요 — 위의 ✗ 메시지를 확인하세요"
                info "ami-setup.sh는 실행하지 않았어요. 문제를 고친 뒤 다시 실행하면 돼요"
                exit 1
            fi
            ok "마이그레이션 완료 → DB_HOST: ${NEW_HOST}"
            RESULT="로컬 DB → RDS 마이그레이션 완료"
            ;;
        connect)
            if connect_only; then
                RESULT="RDS에 연결만 바꿈 (RDS 데이터 그대로)"
            else
                RESULT="변경 없음 (RDS 연결 실패, 로컬 DB 그대로)"
            fi
            ;;
    esac
fi


########################################
# 4단계: 새 인스턴스 설정·점검 (ami-setup.sh)
########################################
step_header "[4/4] 새 인스턴스 설정·점검 (ami-setup.sh)"
info "ami-setup.sh 실행..."

WP_DIR="${WP_DIR}" bash "${WORK_DIR}/ami-setup.sh"


# ===== 전체 요약 =====
step_header "전체 완료!"
echo ""
info "DB        : ${RESULT}"
info "DB_HOST   : $(get_define DB_HOST)"
info "설정·점검 : 바로 위 ami-setup.sh의 '완료!' 부분을 확인하세요 (✗ 표시가 있으면 확인 필요)"
case "$(get_define DB_HOST)" in
    *rds.amazonaws.com*)
        if command -v systemctl >/dev/null 2>&1 && systemctl is-active --quiet mysql 2>/dev/null; then
            info "로컬 DB는 이제 쓰지 않아요. 꺼두려면: sudo systemctl stop mysql && sudo systemctl disable mysql"
        fi
        ;;
esac
echo ""
