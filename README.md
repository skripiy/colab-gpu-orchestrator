# ⚡ Colab GPU Orchestrator (Локальный GPU-шлюз по запросу)

Локальный менеджер-оркестратор для мини-сервера на **Ubuntu 24.04 без собственного GPU**, который превращает облачные GPU из вашей подписки **Google AI Pro / Ultra (Google Colab Compute Units)** в прозрачные локальные сервисы для любых ваших приложений.

## Что делает сервис

1. **Прозрачный Auto-Wake TCP/HTTP прокси для ваших приложений**
   - Слушает стандартные локальные порты на вашем мини-сервере (`:11434` для Ollama LLM, `:8188` для ComfyUI, `:8190` для Headless Blender Cycles OptiX, `:8195` для PyTorch/CUDA расчётов + любые ваши профили).
   - Когда ваше приложение стучится на порт, прокси **удерживает соединение**, автоматически поднимает Colab с нужным GPU (с цепочкой отказоустойчивости, например `L4 → T4`), ждёт готовности обратного SSH-туннеля и пропускает запрос.
2. **Безопасный Reverse SSH через 1 PAT-порт на роутере**
   - Виртуалка Colab сама подключается к вашему белому IP (`WAN :2222 → Ubuntu :22`) под бесправным системным пользователем `colabtunnel` (`/usr/sbin/nologin` + `restrict,port-forwarding,permitlisten="127.0.0.1:*"`).
   - Внутри одного SSH-соединения пробрасываются и рабочий порт GPU-сервиса, и управляющий канал телеметрии (`nvidia-smi` + команды сохранения кэша).
3. **Быстрый повторный запуск (Кэш в Google Drive)**
   - Веса моделей, wheel-кэш пакетов, бинарники Blender и результаты сохраняются в `/content/drive/MyDrive/colab-gpu-cache/<profile_id>` и опционально архивируются перед выключением (`pre_stop_script`).
4. **Автогашение и тройная защита баланса Compute Units**
   - **Idle TTL:** если через порт нет трафика `N` секунд (например 5 минут), оркестратор сохраняет кэш и вызывает `colab stop -s <session>`.
   - **Dead Man's Switch внутри Colab:** если дома пропал свет/интернет и от мини-сервера 5 минут нет heartbeat-пинга, агент внутри Colab сам вызывает `google.colab.runtime.unassign()`, спасая баланс от сгорания.
   - **Бюджетный предохранитель и Зомби-контроль:** регулярный опрос `colab usage` и `colab sessions`, блокировка при достижении неснижаемого резерва CU, суточный лимит и гашение забытых сторонних сессий.

---

## Быстрый старт (Локальная проверка / Windows или Linux в режиме симуляции)

```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

Откройте `http://127.0.0.1:8080` — в режиме **SIMULATION** можно протестировать автопробуждение портов, API интеграцию, таймеры автогашения и бюджетные лимиты без расхода реальных Compute Units.

---

## Запуск в Docker (Рекомендуется для Ubuntu 24.04)

В образе [Dockerfile](Dockerfile) уже предустановлены Python 3.12, `uv`, официальный `google-colab-cli` и настроен `HEALTHCHECK` на `/api/v1/health`.

### Вариант 1: Боевой запуск на Ubuntu 24.04 (`network_mode: host`)
`docker-compose.yml` использует `network_mode: host`, чтобы контейнер напрямую видел обратные SSH-туннели (`127.0.0.1:<port>`), открытые хостовым `sshd`, и мог динамически открывать любые локальные порты новых GPU-профилей без пересборки контейнера.

1. Скопируйте проект на Ubuntu 24.04 и запустите скрипт автонастройки (соберёт контейнер, сгенерирует SSH-ключ и настроит изолированного пользователя `colabtunnel` на хосте):
   ```bash
   sudo bash deploy/install_docker_ubuntu24.sh
   ```
2. Выполните одноразовый OAuth-вход в Google Colab внутри контейнера (токены сохранятся в Docker volume `colab_cli_config`):
   ```bash
   docker compose exec -it colab-gpu colab usage
   ```
3. Настройте на роутере правило PAT `WAN TCP :2222 ➔ <IP-Ubuntu>:22` и впишите ваш белый IP во вкладке **«🔐 Сеть (Router PAT / SSH)»** на `http://<IP-Ubuntu>:8080`.

### Вариант 2: Тест в Docker Desktop на Windows / macOS (`bridge`)
На Windows/macOS `network_mode: host` не пробрасывает порты на хост по умолчанию — используйте `docker-compose.bridge.yml` (запускается в режиме симуляции без траты Compute Units):
```bash
docker compose -f docker-compose.bridge.yml up -d --build
```
Веб-панель откроется на `http://127.0.0.1:8080`.

---

## CI/CD (GitHub Actions + GHCR + автодеплой на Ubuntu 24.04)

В репозитории настроены два пайплайна:
1. **[.github/workflows/ci.yml](.github/workflows/ci.yml)** — на каждый `push` и `pull_request` запускает `ruff check`, `pytest`, проверку bash-скриптов (`bash -n` + `shellcheck`), валидацию всех `docker-compose*.yml`, сборку Docker-образа и **smoke-тест** контейнера (`/api/v1/health` + `colab --help`).
2. **[.github/workflows/cd.yml](.github/workflows/cd.yml)** — на `push` в `main` или тег `v*.*.*` публикует готовый Docker-образ в **GitHub Container Registry (`ghcr.io/skripiy/colab-gpu-orchestrator:latest`)** и, если включён автодеплой, сам обновляет контейнер на вашем Ubuntu 24 мини-сервере через [docker-compose.prod.yml](docker-compose.prod.yml).

### Как включить автодеплой на ваш мини-сервер (опционально)
В настройках репозитория GitHub (**Settings → Secrets and variables → Actions**) добавьте:
* **Variables:**
  * `ENABLE_AUTO_DEPLOY` = `true`
  * `DEPLOY_DIR` = путь к проекту на Ubuntu (по умолчанию `/opt/colab-gpu`)
* **Secrets:**
  * `DEPLOY_SSH_HOST` — белый IP или DDNS вашего роутера
  * `DEPLOY_SSH_PORT` — внешний PAT-порт на роутере (например `2222`)
  * `DEPLOY_SSH_USER` — ваш деплой-пользователь на Ubuntu с правом запускать `docker` (не `colabtunnel`!)
  * `DEPLOY_SSH_KEY` — приватный SSH-ключ для деплоя

---

## Боевое развёртывание на Ubuntu 24.04 (без Docker, через systemd)

1. Скопируйте проект на ваш Ubuntu 24 мини-сервер и запустите установщик:
   ```bash
   sudo bash deploy/install_ubuntu24.sh
   ```
   Скрипт установит `uv`, официальный `google-colab-cli`, настроит изолированного пользователя `colabtunnel` с вашим Ed25519-ключом и запустит systemd-службу `colab-gpu-orchestrator` на порту `8080`.
2. Выполните одноразовый вход в Google-аккаунт в терминале Ubuntu:
   ```bash
   colab usage
   ```
3. На роутере с белым IP настройте **одно правило PAT (Port Forwarding)**:
   - Внешний TCP-порт (например `2222`) ➔ локальный IP вашей Ubuntu 24, порт `22`.
4. Откройте `http://<IP-вашей-Ubuntu>:8080`, перейдите на вкладку **«🔐 Сеть (Router PAT / SSH)»**, впишите ваш белый IP (или DDNS) и порт `2222` и нажмите **Сохранить**.
5. Если на Ubuntu 24 активен фаервол `ufw`, откройте входящий SSH для обратного туннеля и порты шлюза для локальной сети:
   ```bash
   sudo ufw allow 22/tcp
   sudo ufw allow from 192.168.0.0/16 to any port 8080,11434,8188,8190,8195 proto tcp
   ```

---

## Проверка и диагностика на Ubuntu 24.04

* **Проверить логи службы оркестратора:**
  ```bash
  journalctl -u colab-gpu-orchestrator -f
  ```
* **Проверить, что PAT и ограниченный SSH-ключ работают (с любого внешнего узла или с самой Ubuntu через белый IP):**
  ```bash
  ssh -N -T -i data/ssh/colab_tunnel_ed25519 -p 2222 colabtunnel@<ВАШ_БЕЛЫЙ_IP>
  ```
  Команда должна «повиснуть» без ошибок (это означает успешное подключение без shell). Если просит пароль — проверьте `sudo bash deploy/setup_tunnel_user.sh`.
* **Проверить реальный баланс и забытые сессии вручную:**
  ```bash
  colab usage
  colab sessions
  ```
* **Про кэш Google Drive:** если в headless-сессии `google-colab-cli` диск `/content/drive/MyDrive` не примонтирован, удалённый агент автоматически переключится на локальный `/content/.colab_cache` и отобразит это на карточке сервиса в веб-панели (`Кэш: Google Drive` или `Локальный (/content)`). При наличии кэша HuggingFace (`HF_HUB_ENABLE_HF_TRANSFER=1`) повторное скачивание весов на канале Google занимает ~30–60 сек.

---

## Как подключать ваши приложения

* **Вариант А (Zero-code / прозрачный порт):** просто укажите в вашем приложении адрес `http://<IP-Ubuntu>:11434` (Ollama), `:8188` (ComfyUI) или `:8190` (Blender). При первом запросе GPU проснётся автоматически (холодный старт ~25–60 сек), отработает серию запросов и сам погаснет после простоя.
* **Вариант Б (Явный прогрев через REST API):**
  ```bash
  curl -X POST http://<IP-Ubuntu>:8080/api/v1/profiles/ollama-llm/ensure
  ```
* **Вариант В (Пакетный Python/CUDA скрипт):**
  ```bash
  curl -X POST http://<IP-Ubuntu>:8080/api/v1/jobs \
    -H "Content-Type: application/json" \
    -d '{"gpu_type":"L4","script_code":"import torch; print(torch.cuda.get_device_name(0))"}'
  ```

---

## Скачивание моделей с Google Drive

На карточке каждого GPU-профиля есть кнопка **«📦 Модели GDrive»**, позволяющая привязать к профилю файлы и папки с Google Drive (`.safetensors`, `.gguf`, LoRA, чекпоинты, архивы `.zip`/`.tar.gz`/`.tar.zst`).

Поддерживаются 3 способа скачивания внутри Colab (с автоматическим пропуском, если файл уже скачан):
1. **Публичная ссылка / File ID (`gdown`, без авторизации):** просто вставьте ссылку на файл (`https://drive.google.com/file/d/...`) или папку (`https://drive.google.com/drive/folders/...`).
2. **Приватный Google Drive (`rclone`):** вставьте содержимое вашего `rclone.conf` на вкладке **«🔐 Сеть (Router PAT / SSH)»**, а в качестве источника укажите путь вида `gdrive:Models/flux1-schnell.safetensors`. Конфиг передаётся в Colab только в RAM (`/dev/shm`).
3. **Смонтированный `MyDrive`:** путь вида `MyDrive/models/my_model.gguf` копируется напрямую из `/content/drive/MyDrive/...`.

Скачивание запускается **автоматически при старте GPU** (до запуска Ollama/ComfyUI) или **в любой момент по API** прямо в работающую сессию:
```bash
curl -X POST http://<IP-Ubuntu>:8080/api/v1/profiles/comfyui-studio/models/sync \
  -H "Content-Type: application/json" \
  -d '{"auto_wake": true}'
```
