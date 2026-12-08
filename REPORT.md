# 巡检记录 WAL 恢复台 —— 实现与实测报告

日期：2026-12-08　工作目录：`/workspace`　分支：`main`（初始提交 `6b9be73`，本次改动尚未提交）

## 1. 任务要求与交付对照

| 要求 | 交付物 | 验证 |
| --- | --- | --- |
| Flask 网页，上传配套主库 + WAL，假定 WAL 未回写主库 | `app/server.py` + `templates/index.html` + `static/app.js`；上传表单两个文件位；样例严格按“checkpoint 基线 + 之后 WAL”构造 | 28 个自动化测试、12 项 HTTP E2E 全过 |
| 标出 WAL 首处损坏或截断位置 | `app/wal_recover.py` 逐帧校验，输出 `FirstIssue`（类型、帧号、字节偏移 hex/dec、缺失字节数、说明）；页面红色结论横幅 + 帧明细表红行 | 截断样例定位 `0x000090F8` 第 9 帧；损坏样例定位 `0x00009108` 第 9 帧校验字段；另有 8 种合成坏尾测试 |
| 只列出在此之前通过校验的完整提交 | 仅把带非零“提交库页数”标记、且全部帧校验通过的帧组计为 commit；首错即停；坏尾中的未提交残帧单列 `pending_frame_count` 并排除 | 主样例只列出 #1/#2/#3；坏帧位于事务中段时整笔不落列表（合成测试） |
| 选一笔预览当时的巡检记录 | `/api/jobs/<id>/preview/<seq>` 重建后只读查询 `inspection_records`，前端表格渲染 | #2 预览 18 条、含 `XJ-20261207-018`；#3 为误删后 8 条 |
| 下载与预览一致、可单独打开的 SQLite | 预览与下载共用同一个重建文件 `recovered/commit_<seq>.sqlite`；下载件规范化为普通 SQLite 模式 | E2E 断言下载字节 == 预览所用产物字节；下载件 `integrity_check=ok`、18 行、`journal_mode=delete`、无 `-wal` 旁车 |
| 上传原件保持原样 | 上传字节写入任务目录 `original_main/original_wal`；代码从不用 sqlite 打开原件；所有重建写新文件 | E2E 回下载原件与样例源文件 `cmp` 完全一致；单元测试比对 SHA-256 前后不变 |
| Docker Compose 启动 | `Dockerfile`（python:3.11-slim + gunicorn）、`docker-compose.yml`（端口 8000 + 命名卷） | Compose YAML 解析通过；容器内启动命令与本地实测命令一致（见 §5、§7 余项） |
| 附误删和日志截断样例 | `samples/make_samples.py` 用真实 SQLite 生成 3 个案例并自检；文件已随仓库提供；页面可一键分析、可下载原始文件 | 生成器自检 3 案例全 `[OK]`；页面三个样例按钮与下载链接实测 200 |
| 写明实现、实测结果和余项 | 本文件 + `README.md` | — |

## 2. 运行环境（本沙箱实测）

- Debian GNU/Linux 12 (bookworm)，Python 3.11.2，标准库 `sqlite3` 链接 SQLite **3.40.1**。
- 初始环境无 Flask / pip / pytest / sqlite3 CLI / docker，当前用户 uid=1001 且无 sudo。
- 有 PyPI 网络；用 `python3 -m venv .venv --without-pip` + 官方 `get-pip.py` 引导后，
  在 `/workspace/.venv` 安装 **Flask 3.1.3**、**gunicorn 27.0.1**（测试另用标准库 `unittest`，未装 pytest）。
- **本沙箱没有 docker / podman / containerd 二进制，也没有 `/var/run/docker.sock`**，
  因此无法在此实际 `docker compose build/up`；这是本报告唯一未能就地执行的验收项，
  已用完全相同的 gunicorn 入口与配置在本机完成等价实测（§5）。

## 3. 实现方案

### 3.1 WAL 解析（`app/wal_recover.py`，纯标准库）

SQLite WAL 布局（<https://www.sqlite.org/walformat.html>）：

- 32 字节头：`magic u32@0`（`0x377f0682` 或 `0x377f0683`）、`formatVersion u32@4`（3007000）、
  `pageSize u32@8`、`checkpointSeq u32@12`、`salt1 u32@16`、`salt2 u32@20`、
  `headerChecksum u32@24/28`；多字节整数一律大端。
- 帧 = 24 字节帧头 + `pageSize` 字节页镜像：
  `pgno u32@0`、`dbSizeAfterCommit u32@4`（**非 0 即提交帧**，值为提交后库页数）、
  `salt1/salt2@8/12`、`checksum1/2@16/20`。
- 校验和为两个 u32 累加器，按 8 字节块迭代：
  `s1 = s1 + w0 + s2; s2 = s2 + w1 + s1`（32 位回绕）。
  头校验覆盖头前 24 字节、初值 0；帧校验覆盖**帧头前 8 字节 + 整页镜像**，
  初值为**上一帧校验结果**（链式），第一帧以头校验值为种子。
  校验字的字节序由 magic 决定，本实现不硬编码，而是**用头校验和在大端/小端两种字序下各算一次自动识别**。
  实测本机 SQLite 3.40.1 写出的样例：魔数字节 `37 7f 06 82`（BE=0x377F0682），
  头校验在**小端（x86 原生）字序**下匹配，与扫描结果一致。

扫描状态机要点：

1. 头不足 32 字节 / 魔数非法 / 版本不符 / 页大小非 2 的幂或越界 / 头校验两种字序都不匹配
   → 生成致命 `FirstIssue`（对应偏移 0/4/8/24），不产出提交。
2. 从偏移 32 起按 `24 + pageSize` 定长步进：
   - 剩余 < 24 → `truncated_frame_header`，定位当前帧边界，`detail_offset=EOF`；
   - 剩余 < 整帧 → `truncated_frame_page`，报“应有 X、实剩 Y、缺 Z”，首缺失字节=EOF；
   - 帧 salt 与头 salt 不符 → `salt_mismatch`（旧 WAL 纪元/残留尾帧），定位帧头 salt 字段；
   - 复算链式校验和与帧内存储值不符 → `checksum_mismatch`，定位帧校验字段偏移（帧起点+16）；
   - 全部通过才把帧计入 `frames` 并推进校验链；遇到 `dbSize != 0` 的帧闭合一笔 `CommitInfo`
     （记录序号、帧范围、字节区间、库页数、涉及页号）。
3. 首错即停止；最后一笔没有提交帧的已校验帧计入 `pending_frame_count`（SQLite 崩溃语义下会回滚，不可选）。

### 3.2 时点重建（同文件 `build_reconstructed_image`）

- 校验主库头魔数并读取其页大小（偏移 16 的 u16，值 1 表示 65536），与 WAL 头页大小不一致直接报错
  （防止“不配套”的主库/WAL 被误恢复）。
- 以 `commit.db_pages * pageSize` 分配映像，先拷贝主库字节（主库是 checkpoint 页对齐映像），
  再按帧序把**所选提交及其之前所有合法帧**的页镜像写到 `(pgno-1)*pageSize`。
  帧按 WAL 顺序覆盖同一页的多次修改，天然得到该提交时点状态。
- `patch_standalone_header` 权威写回头部页大小字段与偏移 28 的库页数，
  并把偏移 18/19 的文件格式版本从 WAL 的 `2/2` 改为普通回滚日志模式 `1/1`
  （样例主库头实测为 `10 00 02 02`、页计数 4），使下载件在任何 SQLite 客户端中无需 `-wal` 旁车即可打开。
- 重建只操作 `bytearray` 与任务目录新文件；`main_bytes/wal_bytes` 不被修改。

### 3.3 Web 层（`app/server.py`，Flask 3）

- 无内存态：每个任务一个 UUID 目录 `data/jobs/<job_id>/`，保存 `original_main`、`original_wal`
  （原始字节）、`meta.json`（原文件名/大小/SHA-256/来源）、`analysis.json`（完整分析）、
  `recovered/commit_<seq>.sqlite`（懒构建、原子替换）。gunicorn 多 worker 下靠共享磁盘工作。
- 路由：`GET /`（页面+样例卡片）、`GET /healthz`、`POST /api/analyze`（multipart 上传）、
  `POST /api/sample/<case_id>`（内置样例走同一管线）、`GET /api/jobs/<id>/analysis`、
  `GET /api/jobs/<id>/preview/<seq>`、`GET /jobs/<id>/download/<seq>`、
  `GET /jobs/<id>/original/<main|wal>`、`GET /sample-files/<case>/<file>`。
- 上传侧校验：两文件必填、非空、主库魔数；`MAX_CONTENT_LENGTH` 默认 256 MiB 并返回 413 JSON；
  job_id / case_id 正则白名单；`send_from_directory` 处理样例文件下载（防路径穿越）。
- 分析时做**建议性 enrichment**：用主库副本统计基线巡检行数；对每笔提交各重建一次到临时文件，
  用只读连接统计 `inspection_records` 行数后删除临时文件。失败只记 `note`，不影响主流程。
- 预览（`app/inspect_db.py`）：URI `mode=ro` 打开重建产物；自动探测巡检表
  （优先 `inspection_records` 等命名，再按 `inspect/patrol/record/巡检/记录` 关键词，最后取首个用户表）；
  `PRAGMA table_info` 取列，COUNT + 按主键/rowid 排序取前 2000 行，值做 JSON 安全转换（BLOB 描述化）。
- **预览与下载共用 `get_recovered_file()` 的同一磁盘文件**，从机制上保证“所见即所下”。
- 原件保护：服务端从不以 SQLite 打开 `original_main/original_wal`（它们也没有 `-wal` 旁车命名），
  杜绝 SQLite 自身恢复/检查点改写上传件。

### 3.4 前端（`templates/index.html` + `static/app.js` + `static/style.css`，无构建步骤）

- 中文单页：拖拽/点选两个文件框；样例卡片“一键分析”与原始文件下载。
- 结论区：首错横幅（类型中文映射、hex/dec 偏移 chip、帧号、完整说明）、WAL 元信息网格。
- 提交卡片：序号、帧区间 hex、帧数、库页数、该时点记录数，以及相对上一时点的
  `新增 N / 减少 N·疑似删除` 徽标；样例推荐点加“样例推荐恢复点”并在载入后自动预览。
- 预览表（sticky 表头、NULL/BLOB 呈现、长备注换行、2000 行截断提示）与下载按钮；
  帧扫描明细表（前 300 帧 + 坏帧红行占位）；任务原件信息与下载核对链接；toast/错误处理；
  支持 `#sample=<case>` 自动载入。

### 3.5 Docker

- `Dockerfile`：`python:3.11-slim`，先拷 `requirements.txt` 装依赖，再拷 `app/`、`samples/`；
  非 root 用户 `appuser(uid 10001)`；`/app/data` 为任务目录；`HEALTHCHECK` 打 `/healthz`；
  CMD 与本地实测一致：`gunicorn -w 2 -b 0.0.0.0:8000 --timeout 120 app.server:app`。
- `docker-compose.yml`：服务 `wal-recovery`，端口 `8000:8000`，命名卷 `wal_recovery_data:/app/data`，
  注入 `DATA_DIR/SAMPLES_DIR/MAX_UPLOAD_BYTES`，`restart: unless-stopped`。
- `.dockerignore` 排除 `.venv/data/.git/__pycache__/tests/` 等。

## 4. 样例数据（真实 SQLite 时间线）

`samples/make_samples.py` 在临时目录用系统 sqlite3 建库：`PRAGMA journal_mode=WAL`、
`wal_autocheckpoint=0`，建 `inspection_records`（8 列，含 UNIQUE 单号与结果 CHECK）和时间索引；
插入 C0 的 8 条 2026-12-06 记录后执行 `PRAGMA wal_checkpoint(TRUNCATE)`，
实测主库文件即含 8 行基线（immutable 副本核对通过），WAL 重置为新 salt 纪元；
随后在新 WAL 中依次提交：

| 提交 | 内容 | 提交后记录数 |
| --- | --- | --- |
| C1（帧 0–2，偏移 `0x20–0x3068`） | 12-07 早班 5 条（id 9–13） | 13 |
| C2（帧 3–5，`0x3068–0x60b0`） | 12-07 中班 5 条（id 14–18） | **18（恢复目标）** |
| C3（帧 6–8，`0x60b0–0x90f8`） | `DELETE ... WHERE inspect_time 属于 2026-12-07`，删除 10 条（误删） | 8 |
| C4（帧 9–11，`0x90f8–0xc140`） | 误删后手工补录 id 19 一条 | 9 |

每笔事务在 WAL 中恰好 3 帧（页 2 表数据 + 页 3 单号自动索引 + 页 4 时间索引；页 1 自 C0 checkpoint 后未被 DML 修改），页大小 4096，库页数 4。

由同一份真实 WAL 派生三个案例（字节级切片/翻转，不手工伪造校验）：

1. `delete_clean/`：完整 C1–C4，4 提交无异常 —— “误删样例（WAL 完整）”。
2. `crash_delete_truncated/`（**主样例**）：保留到 C3 提交帧结束（`0x90F8`），
   再接 C4 首帧的前 `24 + 4096/4 = 1048` 字节（帧头完整、页镜像只写 1/4），
   总长 38160。解析器报第 9 帧 `truncated_frame_page` @ 帧边界 `0x000090F8`，
   首个缺失字节 `0x00009510`（=EOF）。
3. `corrupt_tail/`：保留到 C3，再接 C4 首帧完整 4120 字节但把页内偏移 +100 处一个字节 `XOR 0xFF`，
   校验和必然失配；报第 9 帧 `checksum_mismatch` @ 校验字段 `0x00009108`，
   存储 `(0C8920EA,56598A7C)` vs 实算 `(8CFD6A41,39852BDA)`。

`make_samples.py` 末尾对每案例调用解析器断言提交数/异常类型，并用重建件打开 sqlite3 核对
`integrity_check=ok` 与 #2 的 18 行、id 1–18。最近一次运行输出：

```
  main.db baseline rows=8 journal_mode=delete
  [OK] delete_clean: commits=4 issue=none commit#2 rows=18 integrity=ok
  [OK] crash_delete_truncated: commits=3 issue=truncated_frame_page commit#2 rows=18 integrity=ok
  [OK] corrupt_tail: commits=3 issue=checksum_mismatch commit#2 rows=18 integrity=ok
```

## 5. 实测结果

### 5.1 自动化测试（最终代码）

命令：`.venv/bin/python -W ignore::ResourceWarning -m unittest discover -s tests`

```
............................
----------------------------------------------------------------------
Ran 28 tests in 0.451s

OK
```

- `tests/test_wal_recovery.py`（16 个）：三案例的提交数/异常类型/偏移；
  #1=13 行、#2=18 行且 id 1–18 与具体内容、#3=8 行且 12-07 单号全消失、
  完整案例 #4=9 行（id 19 在、id 9 不在）；下载式重建件普通连接可开、`journal_mode=delete`、无 WAL 旁车；
  原件 SHA-256 重建前后不变；合成用例覆盖帧头截断（C1 后切 7 字节）、帧边界干净结束、
  事务中段字节翻转导致整笔 C2 不落列表、坏 magic、坏头校验、salt 不符、不足 32 字节、主库/ WAL 页大小不一致报错。
- `tests/test_server.py`（12 个，Flask test client，`DATA_DIR` 指向临时目录）：
  `/healthz`、首页样例按钮、multipart 上传主样例的分析 JSON（3 提交、截断 `0x90F8`、计数 `[13,18,8]`、基线 8）、
  #2 预览 18 行、下载响应头与**下载字节 == `recovered/commit_2.sqlite` 产物字节**且下载件 integrity/行数/模式正确、
  原件回下载与源文件逐字节相等、`/api/sample/corrupt_tail` 与 `delete_clean`、
  不存在提交 404、非 SQLite 主库 400、缺 WAL 400、非法 job_id 404。

### 5.2 真实 HTTP 端到端（gunicorn 2 worker，与 Docker CMD 同入口）

启动：`.venv/bin/gunicorn -w 2 -b 127.0.0.1:8000 --timeout 120 app.server:app`
（`GET /healthz` → `{"status":"ok","samples_available":3,...}`）。

`bash tests/e2e_smoke.sh` 结果：

```
== E2E RESULT: 12 passed, 0 failed ====
```

覆盖：healthz；curl multipart 上传 `crash_delete_truncated`（文件名伪装为
`inspection_main.db / inspection_crash.wal`）→ 分析断言通过（3 提交、`truncated_frame_page@0x000090F8`、
计数 13/18/8、基线 8）；`preview/2` 返回 18 行含 `XJ-20261207-018`；
下载响应含 `attachment` 与 `commit02.sqlite`，下载件经 python sqlite3 验证
`integrity_check=ok / 18 行 / ids 1..18 / journal_mode=delete / 无 -wal`；
`original/main`、`original/wal` 回下载与样例源 `cmp` 一致；
`/api/sample/corrupt_tail` → `checksum_mismatch` 第 9 帧；
`/api/sample/delete_clean` → 4 提交无异常、`preview/4` = 9 行；
非 SQLite 主库 HTTP 400；未列出提交 `preview/99` HTTP 404。

另外手动验证：`/static/app.js` 200（19171 B）、`/static/style.css` 200（12801 B）；
三个 `/sample-files/<case>/main.db|crash.wal` 均 200 且字节数与仓库文件一致
（主库 16384 B；截断 WAL 38160 B）；gunicorn access/error 日志中业务请求全部 200/400/404 符合预期，
无应用异常栈（仅有 gunicorn 27 在 `HOME=/home/node` 不可写时的 control-socket 权限提示，
不影响服务；容器内以 appuser 运行且 HOME 可写，不会出现）。

### 5.3 静态与配置检查

- `/workspace/.venv/bin/python -m compileall -q app samples tests` → 通过。
- `node --check app/static/app.js` → 语法通过（环境自带 Node）。
- `yaml.safe_load(docker-compose.yml)` → 解析通过：服务 `wal-recovery`，卷 `wal_recovery_data`。
- 样例生成器以**系统 Python 3.11（无 Flask）**运行成功，证明核心解析/重建零第三方依赖。

### 5.4 浏览器交互说明

本沙箱无浏览器/无头浏览器，未做真实点击的 UI 自动化；前端逻辑经 `node --check` 语法校验，
其调用的全部 API 均由上述 Flask test client 与 curl E2E 实测，页面 HTML 中样例按钮、
静态资源、下载链接经 HTTP 200 与内容 grep 核对。UI 渲染层建议在目标环境用浏览器人工过一遍
（首次打开主样例会自动选中并预览推荐的第 2 笔）。

## 6. 完工核对

- 新增文件（`git status` 中均为未跟踪；`.venv/`、`data/`、`__pycache__/` 已由 `.gitignore` 忽略）：
  `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`.gitignore`、`requirements.txt`、
  `README.md`、`REPORT.md`、
  `app/__init__.py`、`app/server.py`、`app/wal_recover.py`、`app/inspect_db.py`、
  `app/templates/index.html`、`app/static/app.js`、`app/static/style.css`、
  `samples/make_samples.py`、`samples/cases/{crash_delete_truncated,delete_clean,corrupt_tail}/{main.db,crash.wal,case.json}`、
  `tests/test_wal_recovery.py`、`tests/test_server.py`、`tests/e2e_smoke.sh`。
- 核对方式：全量 `unittest`（28 OK）→ 真实 gunicorn + curl E2E（12 PASS）→ 代码编译/JS 语法/Compose YAML 检查。
- 未执行 `git commit`（按约定仅在用户要求时提交）；当前 `main` 工作区即交付内容。
  本地实测产生的 `data/jobs/*` 为运行时任务数据（已忽略），可随时删除；验证用 gunicorn 已停止。

## 7. 余项与已知限制（如实说明）

1. **Docker 未在本沙箱实跑**：环境无 docker/containerd 且非 root。Dockerfile/compose 已按
   最佳实践编写并通过 YAML/入口一致性核对；请在有 Docker 的机器执行
   `docker compose up --build` 做最终验收（预期 http://localhost:8000 与本文 §5 一致）。
   若基础镜像拉取或网络受限，可改用 `pip install -r requirements.txt && gunicorn -w 2 -b 0.0.0.0:8000 app.server:app`。
2. **规模与内存**：当前实现把整个 WAL 读入字节、分析 JSON 含每帧记录、重建按提交各做一次全量回放；
   对数百 MB / 数十万帧的 WAL 可能占用较多内存与磁盘（上传上限默认 256 MiB）。
   现场超大日志可后续改为流式扫描 + 单遍增量重建与帧 JSON 分页。
3. **格式覆盖**：支持标准 WAL 格式版本 3007000 与 512–65536 页大小、两种校验字序；
   不覆盖 SQLite 实验性 WAL2、加密 SQLCipher、以及带自定义 VFS/校验的变体。
4. **前提假设**：工具针对“WAL 尚未 checkpoint 回写、主库即配套检查点映像”的题目场景；
   若 WAL 曾被 checkpoint 重置（新 salt 纪元），重置点之前的残留旧帧会被正确标为
   `salt_mismatch` 首错并停止，不会跨纪元拼接——这是保守且正确的取证行为，但意味着
   跨越多次 WAL 复用的复杂现场需要先按纪元分段（可作为后续增强）。
5. **表识别**：预览自动探测巡检表（关键词/偏好名），对完全异名的业务库会回退到第一个用户表；
   可在界面增加表选择器（API 已支持 `table` 参数，仅 Web 未暴露）。
6. **运维化能力**：当前无登录认证、无任务过期清理、无审计导出包；任务目录保留全部原件副本与重建文件，
   适合单人值班恢复场景；多人/长期部署需加鉴权、TLS 与保留策略。
7. **UI 未做浏览器自动化**：如 §5.4，建议目标环境人工点选一次“选点恢复 + 坏尾处理”两条主路径。
8. 报告中的实测偏移/计数均来自随附样例与本机 SQLite 3.40.1；不同 SQLite 版本写出的 WAL
   帧布局（每事务帧数、页号）可能不同，但校验与重建按格式规范工作，测试中的合成用例不依赖具体帧数。

## 8. 一键复现

```bash
# 1) 生成/自检样例（系统 python3 即可，仅用标准库）
python3 samples/make_samples.py
python3 samples/make_repair_samples.py   # 迭代二：索引漏记录 / 表读不全样例

# 2) 安装 Web 依赖并跑全部测试（迭代二后共 52 个）
python3 -m venv .venv && . . .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -v

# 3) 启动服务（Docker 或 gunicorn 二选一）
docker compose up --build            # 或：gunicorn -w 2 -b 0.0.0.0:8000 app.server:app

# 4) 另开终端跑 E2E（20 项，含两条索引检修路径）
bash tests/e2e_smoke.sh

# 5) 可选：浏览器级 UI 核对（需 Node.js）
cd tests && npm install && BASE_URL=http://127.0.0.1:8000 npm run test:ui
```

---

# 迭代二：索引检修入口（2026-12-08）

## 9. 本轮要求与交付对照

| 要求 | 交付物 | 验证 |
| --- | --- | --- |
| 给原网页加索引检修入口，值班员从提交列表打开检修 | 每张提交卡片右侧独立的“🛠 索引检修”按钮（`<div class="commit-row">` 包裹两个平级按钮，避免按钮嵌套），点击展开第 2.5 步检修卡片 | jsdom 浏览器级 24 项核对全过；`GET /` 含 `repair-card` |
| 查看 SQLite 完整性检查发现的问题 | 诊断接口运行 `PRAGMA integrity_check`（最多保留 100 条），前端红色问题清单 + 结构化问题徽标（索引漏记录/索引条目数错误/表页损坏/其他） | 漏记录样例显示 `row 18 missing from index idx_inspection_time`；表损坏样例显示 `database disk image is malformed` |
| 可在副本上尝试重建索引 | `repair_database()` 先复制恢复库到 `repaired/commit_<seq>/` 临时副本；显式索引按 `sqlite_master` 原始 SQL DROP+CREATE，主键/唯一自动索引 REINDEX；原恢复库与上传原件全程只读 | 单元测试断言副本路径与原文件不同、原文件损坏状态不变、无 `-wal` 旁车产生 |
| 副本须通过完整性检查才能下载 | 放行门 1：检修后 `integrity_check` 恰为 `ok` | 两门损坏样例分别走到 repaired / failed；失败时下载路由 404 |
| 保留原有索引定义 | 放行门 2：索引指纹 `(name, origin, unique, partial, sql)` 检修前后逐项相等；自动索引不允许 DROP，定义由表结构固定 | `test_repair_rebuilds_and_passes_all_gates` 断言 DDL 原样保留 |
| 确认巡检表主键和各列与检修前一致 | 放行门 3：`PRAGMA table_info` 全列指纹（cid/name/type/notnull/default/pk）+ 主键列名 + WITHOUT ROWID 标记一致 | 两门样例均输出 `主键 ['id'] 与 8 个列定义…一致`；表损坏时 schema 仍可读但扫描门拦截 |
| 核对巡检表时绕开索引、不把整表装入内存 | 所有巡检表读取使用 `SELECT * FROM t NOT INDEXED [ORDER BY rowid]`（WITHOUT ROWID 表退化为无序全扫描），`cursor.fetchmany(500)` 分批，内存中只保留一批 + 滚动 SHA-256；源码级测试保证该函数无 `fetchall` | `StreamingScanTests`：1507 行分 4 批、两次扫描校验和一致；EXPLAIN 显示 `SCAN` 不含 INDEX |
| 巡检表读不全/检修失败时显示原因，旧恢复库仍可按原链接下载 | 扫描错误捕获为 `DatabaseError: ...` 显示在诊断红幅与失败步骤；失败不发布任何副本文件，`repaired-download` 返回 404；原 `/jobs/<id>/download/<seq>` 路由与文件完全不动 | E2E：表损坏样例 404 + 原链接 200；HTTP 测试断言工作目录只剩 `report.json` |
| 上传主库和 WAL 保持原样 | 本轮新增代码只打开 `recovered/` 下的副本（诊断用 `mode=ro` URI，重建用副本可写连接且 `PRAGMA journal_mode=DELETE`），从不触碰 `original_main/original_wal` | E2E 原件 `cmp` 字节一致（沿用迭代一断言，本轮复跑通过） |
| Docker Compose 启动、网页演示 | Dockerfile/compose 无需改动（新模块随 `COPY app` 进入镜像）；本机以与 compose 完全相同的 gunicorn 命令 `-w 2` 实测 | §10.2 实测；Docker 实跑限制同 §7.1 |
| 试过索引漏记录和表读不全两种情形 | 两个新样例 + 单元/HTTP/E2E/UI 四层测试均覆盖两条路径 | §10 |
| 写明实现、实测结果和余项 | 本章节 + README 更新 | — |

## 10. 本轮实现与实测

### 10.1 实现要点（`app/index_repair.py`，纯标准库）

- **只读诊断 `diagnose_database()`**：以 `file:...?mode=ro` URI 打开恢复库（不会创建 `-wal`/`-shm`）。
  产出五类信息：① `integrity_check` 原始消息与 `parse_integrity_issues()` 结构化分类
  （正则识别 `row N missing from index X`、`wrong # of entries in index X`、页/树损坏）；
  ② `PRAGMA index_list` + `sqlite_master` 得到索引指纹（含 `origin=c/u`、唯一、partial、原始 DDL）；
  ③ `PRAGMA table_info` 得到巡检表列/主键指纹并识别 WITHOUT ROWID；
  ④ `stream_full_scan()` 用 `NOT INDEXED` 强制全表扫描、`fetchmany(500)` 分批，
  对每行规范编码喂给滚动 SHA-256，内存峰值与表大小无关；
  ⑤ 每个索引一条 `INDEXED BY` 计数，与全表扫描行数对比暴露“索引路径漏记录”，
  并通过 EXPLAIN QUERY PLAN 注明优化器实际选用的索引（存在更小覆盖索引时优化器不一定用指定索引，
  具体损坏对象以完整性检查条目为准——这是 SQLite 规划器的真实行为，UI 如实标注）。
- **副本重建 `repair_database()`**：先诊断；全表扫描不可读时立即判定失败但仍尝试重建以收集错误信息。
  健康库返回 `not_needed` 且不落盘任何文件。否则复制恢复库 → 临时副本上逐索引重建
  （显式：`DROP INDEX` + 执行原 DDL；自动：`REINDEX 名称`），任何一步失败即整体失败、删除临时副本。
- **四道放行门**（全部通过才 `tmp.replace()` 原子发布 `commit_<seq>_repaired.sqlite`）：
  integrity / index_defs / table_shape / scan_identity（检修后扫描行数与内容 SHA-256 必须等于检修前）。
  报告（步骤、门结果、前后诊断快照）写入 `report.json`，页面刷新后仍能展示上次结果。
- **服务端路由（`app/server.py`）**：新增
  `GET .../repair/<seq>/diagnose`、`POST .../repair/<seq>/run`、
  `GET /jobs/<id>/repaired-download/<seq>`（仅当报告状态为 `repaired` 且文件存在，否则 404）。
  job_id 白名单、提交序号合法性等校验与既有路由一致；多 worker 安全（状态全在共享磁盘）。
  并发安全：同一提交的检修在 `repaired/commit_<seq>/.repair.lock` 上用 `fcntl.flock` 串行化，
  每次尝试使用带 UUID 的唯一临时副本名（`.name.<uuid>.tmp`），发布走原子 `replace()`，
  并在开工时清扫崩溃遗留的临时副本——已用 4 线程并发检修测试与双 worker HTTP 并发实测验证。
- **前端（无构建步骤）**：提交卡片改为 wrapper + 两个平级按钮；检修卡片含诊断区
  （完整性问题清单与徽标、索引对比表、主键/列指纹表、NOT INDEXED 扫描结论）、
  重建按钮与结果区（步骤列表、四个放行门、检修后/前扫描校验和对比、条件出现的检修副本下载按钮、
  始终存在的原恢复库下载链接）。

### 10.2 实测结果（本机，SQLite 3.40.1，gunicorn 2 worker 同 compose 入口）

- 样例生成器 `python3 samples/make_repair_samples.py` 两个案例自检全 `[OK]`：
  重签 WAL 后逐帧校验仍通过（`issue=None`），但库内分别呈现索引漏记录与表页损坏。
- 全量自动化：`python -m unittest discover -s tests` → **52 个测试全部通过**
  （迭代一 28 个 + 本轮 16 个 `test_index_repair.py`（含 4 线程并发检修）+ 8 个检修 HTTP 用例）。
- 真实 HTTP E2E：`bash tests/e2e_smoke.sh` → **20 项断言全部 PASS**，含：
  漏记录样例诊断（18 vs 17）→ 检修四门全过 → 检修副本下载后 `integrity_check=ok`、
  走索引 18 行、DDL 原样；原恢复库链接仍返回**未改动的损坏文件**；
  表读不全样例诊断报 malformed → 检修 failed、无下载地址、`repaired-download` 返回 404、
  工作目录仅剩 `report.json`、原恢复库链接 200。
- 浏览器级核对（jsdom 驱动真实页面与 app.js，桥接 Node fetch 打 gunicorn）：
  `tests/ui_repair_check.mjs` → **24/24 PASS**，覆盖按钮结构（无嵌套 button）、
  诊断渲染、两门路径的成功/失败横幅、下载链接出现条件、预览功能不受影响。
- 原件保护复跑：E2E 中 `cmp` 上传原件与回下载文件字节一致；任务目录下未产生原件旁车文件。

### 10.3 本轮余项（在 §7 基础上补充）

1. Docker 守护进程仍不可用（同 §7.1），compose 未在本沙箱实跑；新模块无新依赖、
   无新环境变量，镜像构建路径（`COPY app ./app`）自动包含，启动命令不变。
2. `INDEXED BY` 的计数是“索引路径整体”体检：当存在更小覆盖索引时 SQLite 可能不使用被点名的索引，
   因此精确损坏对象依赖 `integrity_check` 的结构化条目（UI 已同时展示两者并注明规划器选择）。
3. 检修只修复**索引类**逻辑损坏；表 b-tree 页/记录页本身损坏时按要求拒绝放行——
   这类场景需要页级记录抢救（超出本轮范围），页面会明确提示原因并保留原恢复库。
4. 流式扫描批次大小固定 500 行；超大行（如巨大 BLOB）单行仍会瞬时驻留内存，
   必要时可改为按字节预算动态调整批次。
