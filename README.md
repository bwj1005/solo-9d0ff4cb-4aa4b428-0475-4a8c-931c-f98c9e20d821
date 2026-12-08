# 巡检记录 WAL 崩溃恢复台（Flask + SQLite WAL 取证 + 索引检修）

值班员在巡检记录被误删后，可以把崩溃现场留下的**配套主库**与 **WAL 日志**上传到本网页：
工具逐帧校验 WAL，标出**首处损坏或截断的位置**，只列出该位置之前**通过校验的完整提交**；
选择其中一笔即可预览该时点的巡检记录，并下载一个**与预览一致、可单独打开**的 SQLite 文件。
上传的原件只被读取、保持原样。

恢复库若出现“能读表、走索引却少记录”的情形，值班员还可从提交列表进入**索引检修**：
查看 `PRAGMA integrity_check` 发现的问题，在**恢复库的副本**上尝试重建索引；
副本只有通过完整性检查、保留原有索引定义、且巡检表主键与各列及全表内容都与检修前一致，
才提供下载。巡检表读不全或检修失败时显示原因，旧恢复库仍可按原链接下载。

## 场景与假设

- 主库是最近一次 checkpoint 后的映像；崩溃后这段 WAL **尚未回写主库**（与题目假定一致）。
- WAL 为 SQLite 默认格式（magic `0x377f0682/0x377f0683`，格式版本 `3007000`，页大小 512–65536）。
- 随附样例由**真实 SQLite 引擎**生成：主库停在 2026-12-06 的 8 条基线；WAL 中依次有
  C1 早班新增 5 条、C2 中班新增 5 条（误删前共 **18 条**，恢复目标）、
  C3 按日期误删 12-07 全天 10 条、C4 误删后补录 1 条；之后再构造截断/损坏坏尾。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 页面上点击任一“一键分析样例”即可走通全流程；也可以用“下载主库 / 下载 WAL”取样例文件后手动上传。
- 上传自己的 `main.db` 与 `main.db-wal`（可改名为任意文件名，按内容识别）。
- 任务文件保存在命名卷 `wal_recovery_data`（容器内 `/app/data`），重建产物在
  `/app/data/jobs/<job_id>/recovered/commit_<seq>.sqlite`。
- 停止：`docker compose down`（加 `-v` 会同时删除任务数据卷）。

> 本仓库交付环境本身没有 Docker 守护进程，因此镜像未在该沙箱内实际构建；
> 但 Dockerfile 的启动命令与本地实测命令完全一致（gunicorn 2 worker），
> 全部接口与恢复流程已用同一 WSGI 入口实测通过，详见 `REPORT.md`。

## 本地运行（无 Docker）

需要 Python 3.10+（标准库 `sqlite3` 即可解析 WAL；Web 层依赖 Flask）。

```bash
python3 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 样例文件已随仓库提供；如需重新生成（仅用标准库 sqlite3）：
python3 samples/make_samples.py

# 启动（二选一）：
gunicorn -w 2 -b 0.0.0.0:8000 --timeout 120 app.server:app
# 或：
python -m app.server            # 内置 Flask 开发服务器，端口 8000
```

打开 http://localhost:8000 。

## 使用流程

1. **上传**主库 + WAL（或点“一键分析样例”）。服务端保存原件副本、计算 SHA-256，
   然后解析 WAL：校验头与每帧累计校验和、核对 salt、检测截断。
2. 页面顶部显示 **WAL 校验结论**：绿色=完整；红色=首处异常类型、字节偏移（十六进制/十进制）、
   帧号与可读说明；下方元信息含页大小、salt、校验字序、主库基线行数等。
3. **提交列表**只包含首处异常之前的完整提交（带提交标记的帧组）。每张卡片显示帧区间、
   帧数、库页数、该时点巡检记录数，并与上一时点比较给出 `新增 N / 减少 N·疑似删除` 徽标。
   样例 `crash_delete_truncated` 会高亮“样例推荐恢复点”第 2 笔并自动预览。
4. 点击提交 → 下方表格预览 `inspection_records`（自动探测巡检表，也兼容通用表）。
5. 点“**下载与预览一致的 SQLite 文件**”得到 `*_recovered_commitNN.sqlite`：
   它就是预览读取的同一个文件，已回放所选提交的全部帧、修正头页计数并规范化为普通 SQLite 模式，
   可用 `sqlite3`、DB Browser for SQLite 等直接打开，无需 `-wal` 旁车。
6. **索引检修（可选）**：每张提交卡片右侧有“🛠 索引检修”入口。
   1. 服务端对恢复库做只读诊断：`PRAGMA integrity_check` 的全部问题、索引清单与
      “索引路径 / 绕开索引（`NOT INDEXED`）”行数对比、巡检表主键与各列定义、
      以及绕开索引的**分批流式全表扫描**（每批 500 行，不把整表装入内存）行数与内容校验和。
   2. 点“在副本上重建索引并核对”：显式索引按 `sqlite_master` 里的**原始定义** DROP + CREATE，
      主键/唯一约束的自动索引用 `REINDEX` 原位重建；所有写操作只发生在恢复库的副本上。
   3. 副本必须同时通过四道放行检查才出现下载按钮：
      ① `integrity_check = ok`；② 全部索引的名称/来源/唯一性/定义 SQL 与检修前逐项一致；
      ③ 巡检表主键与每一列定义与检修前一致；④ `NOT INDEXED` 全表扫描可读且行数、
      内容 SHA-256 与检修前完全一致。
   4. 巡检表读不全（如表 b-tree 页损坏）或重建失败时，页面给出具体原因、不提供检修副本下载，
      原恢复库始终可从原 `/jobs/<id>/download/<seq>` 链接下载。
7. “上传原件与任务信息”折叠区可下载两个原件副本并与上传文件比对（字节一致即证明未被改动）。
8. “WAL 帧扫描明细”折叠表给出每帧偏移/页号/提交标记/salt/校验状态，坏帧以红行标出。

## 随附样例（`samples/cases/`）

| 目录 | 内容 | 分析预期 |
| --- | --- | --- |
| `crash_delete_truncated/` | **主样例**：误删 C3 完整提交后，C4 首帧页镜像写入 1/4 时崩溃截断 | 3 笔提交；首处异常 `truncated_frame_page` @ `0x000090F8`（第 9 帧）；选 #2 → 18 条 |
| `delete_clean/` | 同一时间线但 WAL 完整到 C4（含误删与补录） | 4 笔提交、无异常；#2=18 条，#3=8 条（误删），#4=9 条 |
| `corrupt_tail/` | C3 后追加完整帧但翻转一个页字节 | 3 笔提交；首处异常 `checksum_mismatch` @ `0x00009108`（第 9 帧校验字段） |
| `index_missing_rows/` | 提交 #2 的 `idx_inspection_time` 叶子页被删一个单元格并重签 WAL：逐帧校验仍通过，但恢复库走索引只查到 17 行、`NOT INDEXED` 全表扫描 18 行 | 2 笔提交、WAL 无异常；完整性检查报 `row 18 missing from index idx_inspection_time`；索引检修成功，四道放行检查全过，可下载检修副本 |
| `table_unreadable/` | 提交 #2 的巡检表根页页类型被改成非法值并重签 WAL | 2 笔提交、WAL 无异常；完整性检查与 `NOT INDEXED` 扫描均报 `database disk image is malformed`；索引检修被拒绝并显示原因，旧恢复库照常下载 |

每个目录含 `main.db`（配套主库）、`crash.wal`、`case.json`（元数据与预期值）。
重新生成：`python3 samples/make_samples.py`（前三个 WAL 坏尾样例）、
`python3 samples/make_repair_samples.py`（后两个索引检修样例；复用同一真实 SQLite 时间线，
通过篡改页镜像后重算 WAL 链式校验和构造“WAL 合法、库内索引/表页损坏”的场景），生成后都会自动自检。

## HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 健康检查、样例数量 |
| `POST` | `/api/analyze` | multipart：`main`=主库、`wal`=WAL；返回 `job_id` 与完整分析 JSON |
| `POST` | `/api/sample/<case_id>` | 直接分析内置样例 |
| `GET` | `/api/jobs/<job_id>/analysis` | 重新读取任务分析结果与元信息 |
| `GET` | `/api/jobs/<job_id>/preview/<seq>` | 重建第 seq 笔并返回表结构与行 JSON |
| `GET` | `/api/jobs/<job_id>/repair/<seq>/diagnose` | 对恢复库只读诊断：完整性问题、索引清单、`NOT INDEXED` 流式全表扫描与表结构指纹 |
| `POST` | `/api/jobs/<job_id>/repair/<seq>/run` | 在副本上重建索引并执行四道放行检查；成功才返回检修副本下载地址，失败返回原因 |
| `GET` | `/jobs/<job_id>/download/<seq>` | 下载重建后的独立 SQLite 文件（旧恢复库，任何检修结果都不改变它） |
| `GET` | `/jobs/<job_id>/repaired-download/<seq>` | 下载通过全部放行检查的检修副本；未通过或未检修时 404 |
| `GET` | `/jobs/<job_id>/original/{main,wal}` | 下载保存的上传原件副本 |
| `GET` | `/sample-files/<case_id>/<filename>` | 下载随附样例原始文件 |

curl 示例：

```bash
curl -F "main=@samples/cases/crash_delete_truncated/main.db" \
     -F "wal=@samples/cases/crash_delete_truncated/crash.wal" \
     http://localhost:8000/api/analyze
curl http://localhost:8000/api/jobs/<job_id>/preview/2
curl -OJ http://localhost:8000/jobs/<job_id>/download/2
```

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `<仓库>/data` | 任务目录（原件副本、分析 JSON、重建文件） |
| `SAMPLES_DIR` | `<仓库>/samples/cases` | 内置样例目录 |
| `MAX_UPLOAD_BYTES` | `268435456`（256 MiB） | 上传大小上限 |
| `PORT` | `8000` | `python -m app.server` 监听端口（gunicorn/compose 固定 8000） |

## 测试

```bash
# 16 个 WAL 解析/重建单元测试 + 12 个 Flask 接口测试
# + 16 个索引检修单元测试（含并发检修）+ 8 个检修 HTTP 接口测试（共 52）
.venv/bin/python -m unittest discover -s tests -v

# 端到端冒烟（先启动服务；脚本用 curl 打真实 HTTP 并校验下载文件，含 20 项断言）
bash tests/e2e_smoke.sh

# 可选的浏览器级 UI 核对（需要 Node.js；Python 测试不依赖 Node）
cd tests && npm install && BASE_URL=http://127.0.0.1:8000 npm run test:ui
```

实测结果、实现细节与已知余项见 [`REPORT.md`](./REPORT.md)。

## 目录结构

```
app/
  server.py          # Flask 路由、任务存储、预览/下载、索引检修入口
  wal_recover.py     # WAL 头/帧解析、校验和、首错定位、提交分组、镜像重建
  inspect_db.py      # 重建库的只读预览与行数统计、integrity_check
  index_repair.py    # 完整性诊断、NOT INDEXED 分批流式扫描、副本上重建索引与四道放行检查
  templates/index.html
  static/app.js      # 单页交互（上传/样例/提交列表/预览/帧明细/索引检修）
  static/style.css
samples/
  make_samples.py          # 用真实 SQLite 生成三类 WAL 坏尾样例并自检
  make_repair_samples.py   # 重签 WAL 构造“索引漏记录 / 表读不全”两类检修样例并自检
  cases/<case>/{main.db,crash.wal,case.json}
tests/
  test_wal_recovery.py
  test_server.py
  test_index_repair.py
  e2e_smoke.sh
  ui_repair_check.mjs  package.json   # 可选的 jsdom 浏览器级核对
Dockerfile  docker-compose.yml  requirements.txt
```

### 任务目录布局（`DATA_DIR/jobs/<job_id>/`）

```
original_main / original_wal     # 上传原件字节，从不以 SQLite 打开
analysis.json  meta.json
recovered/commit_<seq>.sqlite    # 原恢复库：预览与原下载链接共用，永不被检修改动
repaired/commit_<seq>/
  commit_<seq>_repaired.sqlite   # 仅在四道放行检查全部通过后原子发布
  report.json                    # 每次检修的步骤、放行检查与前后诊断快照
```
