# 每日快照备份派发 API（FastAPI + SQLite）

各机房站点按**当地 IANA 时区**在值班员设定的**不跨午夜、分钟粒度**窗口内，
每日派发一次快照备份任务。备份程序每次调用 `POST /claims` 领取一项任务，
服务端直接用一条带索引的 SQL 找出“当前 UTC 时刻落在窗口段内、且该站点
当地日尚未派发”的站点，无需逐站扫描。

## 需求与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 固定 IANA 时区 | `sites.timezone` 存 IANA 名，Python `zoneinfo` 计算，容器内置 `tzdata` |
| 分钟级、不跨午夜的窗口 | 窗口存为当日分钟数 `start_min/end_min`，校验 `0 <= start < end <= 1440`，拒绝跨午夜 |
| 按当地时钟、每日一次 | 每个当地日物化 UTC 段；`dispatches` 上 `UNIQUE(site_id, local_date)` 硬保证一次/日，并发与重启同样生效 |
| 领用无需逐站扫描 | 窗口预物化为 `window_segments(start_utc, end_utc)`，领用是一条区间命中 SQL（`start_utc <= now < end_utc` + `NOT EXISTS` 已派发） |
| 夏令时回拨，两个重复时段都可领 | 逐分钟 fold 0/1 往返校验，模糊分钟产生两个 UTC 段，均写入物化表，都能被区间查询命中 |
| 同一当地日只派一次 | 无论命中哪个段，唯一键是 `(site_id, local_date)`；第二段命中时该站点已存在派发记录，被 `NOT EXISTS` 过滤 |
| 春跳跳过整个窗口，当天不补派 | 缺口分钟 fold 往返校验全部失败 → 当天无段，`daily_windows.status='skipped'`，无任何可领时刻，也不会事后补派 |
| 改窗口后新领用按新窗口，已派任务可查回 | 改窗口自增 `window_ver`，使当天及以后的物化行失效并按新窗口重建；`dispatches` 快照当时的 `start_min/end_min`，永不被改动，可按站点+当地日查回 |
| 并发领用安全 | 进程内锁 + SQLite `BEGIN IMMEDIATE` 写事务 + 唯一索引兜底；竞态落败方收到 409 |
| 两进程共用库：查询与领用同时成功 | 所有写路径一律 `BEGIN IMMEDIATE`（`Database.immediate()`），杜绝 WAL 下“先读后写”升级失败（`SQLITE_BUSY_SNAPSHOT`/`UNIQUE` 冲突 → 500）；排期查询命中已物化数据时走纯只读快照，永不写库 |
| 首次计算排期不阻塞改窗 | 逐分钟段计算在任何锁/事务之外完成，只在短的 `BEGIN IMMEDIATE` 事务内校验 `window_ver` 后落库；版本变了就按新版本重算，响应的窗口/版本/状态/UTC 段始终同属一版 |
| 重启后状态一致 | WAL 持久化到卷；启动只在库为空时播种，重启不重建数据 |

### DST 段是怎么算出来的（`app/scheduling.py`）

遍历窗口内每个挂钟分钟，分别以 `fold=0/1` 构造本地时间转 UTC，再转回本地：
只有**能精确还原成同一挂钟分钟且 fold 相同**的 UTC 瞬间才有效。

- 普通分钟：仅 fold 0 有效 → 1 个瞬间；
- 回拨模糊分钟：fold 0、fold 1 各有效 → 2 个瞬间（两个重复时段都可领）；
- 春跳缺口分钟：两个 fold 都无法还原 → 丢弃；整窗全丢则当天无段。

有效分钟区间随后在 UTC 轴上合并相邻区间：普通日 1 段，回拨日通常 2 段，
回拨第二次出现跨越 fold 边界时会正确合并成一个连续 UTC 段。

## 数据模型（SQLite，WAL）

- `sites`：站点、时区、窗口分钟数、窗口版本号 `window_ver`
- `daily_windows`：每站点每当地日一行，记录窗口版本与 `open/skipped` 状态
- `window_segments`：物化 UTC 半开区间 `[start_utc, end_utc)`，回拨日多行
- `dispatches`：派发记录，`UNIQUE(site_id, local_date)`，含窗口快照

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/sites` | 站点及当前窗口 |
| POST | `/sites` | 新建站点（code/name/timezone/window_start/window_end） |
| PATCH | `/sites/{id}/window` | 修改窗口 `{"window_start":"HH:MM","window_end":"HH:MM"}` |
| POST | `/claims?at=2026-11-01T05:45:00Z` | 领一项任务；`at` 可省略（取真实当前 UTC），演示时可指定任意 UTC 时刻 |
| GET | `/dispatches?site_id=&local_date=YYYY-MM-DD` | 按站点/当地日查回已派任务 |
| GET | `/sites/{id}/schedule?local_date=YYYY-MM-DD` | 查看某当地日物化出的 UTC 段与 `open/skipped` 状态 |

交互式文档：服务启动后访问 `/docs`。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
curl http://localhost:8000/health
```

SQLite 数据文件位于命名卷 `backup-data`（容器内 `/data/backups.db`）。

## 本地运行（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
BACKUP_DB_PATH=./data/backups.db uvicorn app.main:app --reload
```

## 可指定 UTC 时刻的演示

`demo/demo.sh` 用固定 `?at=` UTC 时刻完整演示：回拨双时段、春跳整天跳过、
普通日一次/日、窗口改动后新领用按新窗口、已派任务查回、非法输入拒绝。

```bash
# 服务已在 localhost:8000 运行后：
BASE_URL=http://localhost:8000 ./demo/demo.sh
```

## 并发演示（本次修复的场景）

`demo/demo_concurrency.sh` 复现并验证修复：排期未生成时，值班员查排期
（API 容器进程）与另一进程的领用（`docker compose exec` 起的第二个进程，
打开同一个 `/data/backups.db`）同时发生——两者都成功；随后 10 个并发领用
（两个进程）对同一站点当地同一天仍只派一次；最后改窗后再查当天排期即为新版。

```bash
docker compose up --build -d
./demo/demo_concurrency.sh
```

播种的 4 个演示站点：

| code | 时区 | 窗口（当地） | 用途 |
| --- | --- | --- | --- |
| ny-fallback | America/New_York | 01:30–02:30 | 回拨双时段（2026-11-01） |
| eu-fallback | Europe/London | 01:15–02:15 | 伦敦回拨（2026-10-25） |
| sh-fixed | Asia/Shanghai | 02:00–03:00 | 无 DST 固定偏移 |
| ny-skip | America/New_York | 02:10–02:50 | 春跳整天被跳过（2026-03-08） |

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests/ -v
```

- `tests/test_scheduling.py`：段计算单元测试（普通日、纽约/伦敦回拨、
  春跳全跳过与部分跳过、边界短窗、时间校验）
- `tests/test_api.py`：API 端到端（一次/日、回拨两段都可领但只派一次、
  春跳不补派、窗口改动、10 线程并发、模拟重启持久化、错误输入）
- `tests/test_concurrency.py`：并发回归（两进程共库时查询与领用同时成功、
  跨进程抢领只派一次、首次计算期间同进程改窗可提交且响应版本自洽、
  改窗风暴下排期响应始终自洽）

## 目录

```
app/
  scheduling.py   # 挂钟窗口 -> UTC 段（fold 往返校验 + 合并）
  db.py           # SQLite 连接/WAL/schema；只读连接与 BEGIN IMMEDIATE 写事务
  service.py      # 锁外算段 + 短写事务物化、领用事务、窗口改动、查询
  main.py         # FastAPI 路由与播种
demo/demo.sh              # 指定 UTC 时刻的 curl 演示
demo/demo_concurrency.sh  # 两进程共库的并发演示（本次修复场景）
tests/            # pytest 单元 + 集成 + 并发回归测试
Dockerfile, docker-compose.yml, requirements.txt
```
