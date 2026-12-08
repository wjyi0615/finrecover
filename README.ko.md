# FinRecover

**Don't just back up. Be ready to recover.**

### 한 대에서 복구 훈련 실행하기

Docker를 시작한 뒤 저장소 루트에서 실행하세요. 별도 DB나 인증 정보는 필요 없습니다.

```sh
./demo/run-recovery-drill.sh
cat recovery-report.json
```

[합성 데이터 전용 데모](demo/README.md)는 암호화한 백업을 새 PostgreSQL에 복구하고
스키마와 행 해시를 검증합니다. 백업 시점의 재고 **13개**가 복구되고, 이후 입고분을
포함한 원본 재고 **20개**가 유지되는지 확인합니다. 외부 백업이나 복구 대상은 지정할 수
없습니다. Docker 없이 Mac에서 실행하는 방법도 안내 문서에 있습니다.

### 제품 현황

복구 준비도를 중심에 둔 경량 셀프호스팅 인프라 운영 플랫폼입니다.
애플리케이션 소스 수정 없이 PostgreSQL 도구와 Restic을 연결하고,
백업을 실제로 복구할 수 있는지 확인하는 운영 흐름을 목표로 합니다.

**현재는 실험 단계입니다.** 설정 검증과 PostgreSQL Custom Format 백업,
Restic 암호화 저장·서비스별 스냅샷 조회를 제공합니다. 백업 작업 이력은 로컬 SQLite에
기록합니다. 복구·검증 명령은 아직 비활성 상태입니다.

[Phase 5.2–5.4 실험](https://github.com/wjyi0615/finrecover/pull/62)에서는
일회용 Linux 환경과 합성 데이터로 복구, 독립 검증, 작업 이력 연결을 확인했습니다.
실제 배포 환경은 아직 승인되지 않았습니다. 먼저 [호스트 장애 시 종료 검증](docs/recovery.md#deployment-preflight)에서
복구 호스트가 멈춰도 기한 안에 쓰기를 차단할 수 있는지 확인해야 합니다.

- `finrecover status`로 서비스별 마지막 작업을 조회합니다.
- `finrecover history SERVICE --limit 10 --json`으로 최근 작업을 조회합니다.
- 백업에 별도 `--state-dir`을 사용했다면 조회에도 같은 경로를 지정하세요.
- 조회 기본값은 20건이며 최대 100건입니다. `running`은 마지막으로 기록된 상태이며
  실제 프로세스가 실행 중인지는 확인하지 않습니다.

비정상 종료 후에는 다음 백업 요청이 서비스 잠금을 확보한 뒤 이전 작업을 확인합니다.
업로드 여부가 불확실하면 새 백업을 시작하지 않고 종료합니다. 표시된 작업 ID로
이력과 Restic 스냅샷을 확인한 뒤 재실행 여부를 결정하세요.

[백업 설정과 제한사항](docs/backup.md)을 먼저 확인하세요.
`finrecover backup SERVICE --json`, `finrecover snapshots SERVICE --json`으로 실행합니다.
Restic 저장소는 운영자가 명시적으로 초기화해야 하며 자동 초기화·삭제는 하지 않습니다.
시작 시각은 정확한 데이터 복구 시점이 아닙니다.
운영 데이터 보호 용도로 사용하지 마세요. PyPI에도 배포하지 않았습니다.

## 개발 환경 실행

Python 3.12+와 [uv](https://docs.astral.sh/uv/getting-started/installation/)가 필요합니다.
현재 브랜치를 받은 디렉터리에서 실행합니다.

```sh
uv sync --locked --group dev
uv run --locked finrecover --help
uv run --locked finrecover --version
uv run --locked finrecover init
# finrecover.yaml이 참조하는 환경변수를 설정한 후 실행
uv run --locked finrecover validate --json
uv run --locked finrecover doctor --json
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

`init`은 기본 `finrecover.yaml`을 권한 0600으로 생성하며 기존 파일·디렉터리·
심볼릭 링크를 덮어쓰지 않습니다. 다른 경로는 `init --config PATH`로 지정합니다.
`validate` 실행 전 `DATABASE_URL`, `RECOVERY_DATABASE_URL`, `RESTIC_REPOSITORY`,
`RESTIC_PASSWORD`를 안전한 방식으로 환경변수에 설정하세요. YAML에는 값이 아닌
변수 이름만 저장합니다. `.env` 자동 로딩과 `${...}` 치환은 제공하지 않습니다.

검증은 오프라인으로 스키마와 환경변수의 존재·빈 값만 확인합니다. DB 접속,
인증 성공, 복구 대상의 안전성을 증명하지 않습니다. `doctor`는 PostgreSQL 도구와
Restic의 버전 명령만 실행합니다. 필수 도구가 없으면 종료 코드 1이며,
Docker/Compose는 선택 항목입니다. 단위 테스트는 해당 도구 설치가 필요 없습니다.

종료 코드: 성공 0, 실행·필수 도구 실패 1, 설정·사용법 오류 또는 기존 파일 충돌 2.
구현된 명령은 `--json` 출력을 지원합니다. 입력값·환경변수 값·
원시 외부 도구 오류·로컬 절대 경로를 출력하지 않습니다.
서비스 이름은 영문 소문자로 시작하고 소문자·숫자·`_`·`-`로 된 1–63자이며 중복을
허용하지 않습니다. 설정 버전은 정수 1이고 모든 필수 필드가 있어야 합니다.
알 수 없는 필드, 중복 YAML 키, alias/merge key, 64 KiB 초과 및 과도한 중첩은 거부합니다.
[전체 설정 규칙과 제한사항](docs/configuration.md)을 확인하세요.

## v0.1.0 목표 및 한계

YAML 검증, PostgreSQL 논리 백업, Restic 저장·조회, 격리된 빈 DB 복구,
복구 후 검증, SQLite 이력, Docker Compose 통합 테스트가 목표입니다.
운영용 복구·검증 명령은 [Issue #7](https://github.com/wjyi0615/finrecover/issues/7)의
신뢰 및 격리 조건을 충족할 때까지 비활성 상태입니다.
Restic 파일 무결성과 데이터베이스 복구 가능 여부는 별개로 확인합니다.
Web UI, 상주 서버, AI, 스케줄러, 범용 플러그인 시스템은 이번 범위가 아닙니다.

대상 플랫폼은 Linux AMD64/ARM64입니다. CI 정의는 두 아키텍처에서 Python
3.12/3.13을 검사하지만, 정의만으로 실제 실행 성공을 주장하지 않습니다.
macOS 로컬 검증과 Linux CI 결과는 구분해 PR에 기록합니다.

[요구사항](docs/requirements-v0.1.md) · [설계](docs/architecture.md) ·
[복구 안전성](docs/recovery.md) · [로드맵](ROADMAP.md) ·
[기여](CONTRIBUTING.md) · [보안](SECURITY.md) · [Apache-2.0](LICENSE)
