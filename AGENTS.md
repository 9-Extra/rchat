# rchat（AIRP 后端）

极简版 SillyTavern：一条命令起单进程后端 + 单页前端，和 AI 跑长线角色扮演。
两个差异化点：`world_run` 持久 Python 沙盒（判定、记账、状态），以及**对前缀缓存友好的上下文组装**。
不兼容 SillyTavern 的预设/角色卡格式，用的是本仓库自己的简化格式。

本文件写给改代码的人（AI）：只记读代码读不出来的取向、约束与坑。面向使用者的用法与配置说明在 `README.md`，别把那些内容搬回来。

## 动手前先接受的取向

1. **前缀缓存 > 省 token。** 上下文开头到上一次输出的前缀必须逐字稳定。任何在头部插内容、改动 model/tools/thinking、给请求加 `response_format` 的改动，先问一句「会不会破坏前缀」。为了缩短输入而裁剪/改写上下文，通常是亏的。
2. **单进程、无数据库** 状态只有在磁盘（`sessions/`、`auth_sessions.json`）和进程内表（`_active` / `_runtimes` / `_locks` / `_session_errors`）两处。
3. **前端零构建。** `app/static/index.html` 单文件（内联 CSS/JS）。

## 开工与收工

- 运行时要求 Python ≥ 3.14（`pyproject.toml`）；`uv run` 会自动取合适的解释器。
- 人工联调固定用 `uv run -m main --port 25531 --no-browser --no-keep-awake`，不要占用户正在用的 25530。
- 配置格式有变动时同步 `config.yaml.example`（`config.yaml` 是本机真实配置，不进版本库）。
- `preset/` 与 `games/` 只有白名单文件进版本库（见 `.gitignore`），个人预设与角色卡留在本地。

## 代码地图

| 位置 | 职责 |
|---|---|
| `main.py` | 参数、启动期 config 校验、uvicorn、keep-awake |
| `app/config.py` | `Settings`（config.yaml 快照，按 mtime 缓存）与 `TurnConfig`（一次请求实际生效的值）；**默认值只在这里定义** |
| `app/core.py` | 预设解析与宏渲染、工具 schema 与白名单、`build_input` 上下文拼装、会话与落盘（`create_session` / `session_key` / `_atomic_write_text`）、压缩切点 `compact_cut` |
| `app/llm.py` | 正文工具循环与选项请求，两种 `api_type` 的实现（请求/响应都是普通 dict） |
| `app/llm_transport.py` | 手写 HTTP + SSE 传输层：URL 拼装、重试、流内错误、把 `data:` 解成 dict |
| `app/server.py` | 端点、SSE 转发、会话锁与并发槽位、鉴权中间件 |
| `app/tools.py` | 工具分发；文件工具、联网工具 |
| `app/shell.py` | shell 解释器探测、环境描述（`describe`）、命令执行与进程树清理 |
| `app/world.py` | world_run 的持久 exec 命名空间、快照（含压缩后的平移）、PTC 绑定 |
| `app/auth.py` | 账号校验、登录态、登录限速 |
| `app/text.py` | 纯文本小工具：`truncate_middle`（工具输出统一截断） |
| `app/static/index.html` | 全部前端 |
| `preset/` `games/` | 预设与角色卡；`GM-safe.md` / `GM-ptc.md` 是可提交示例 |
| `gm_client.py` | 外部 agent 测卡 CLI（走线上 HTTP/SSE，只用 stdlib + httpx、不 import `app.*`）；测试方法 skill 在 `skills/rchat-card-test/` |
| `deploy/` | systemd / Caddy / nginx / TLS，运维看 `deploy/README.md` |

## 硬约束

### 配置
- 默认值只在 `app/config.py`；下游只做属性访问，**不写 `config.get(key, 默认)`**，避免多重fallback掩盖错误。加新键的流程：常量与校验进 `config.py` → 由 `Settings` 补全 → 需要按会话覆盖的再加进 `state.json` 与 `build_turn`。
- `core.build_turn(state)` 是 `TurnConfig` 的唯一构造点。`server` 的预览 / 正文 / 重掷选项三个入口共用同一个 `TurnConfig`，所以上下文形状与请求形状不可能各说各话。新增请求期参数走这里，别在半路重新读 config。

### 会话与落盘
- **用户级默认配置与用户会话分开**：存 `sessions/<user>/user_config.json`（本地模式 `sessions/user_config.json`），删除任何会话都不影响它。字段为 `preset`、`endpoint`、`temperatures`（按端点下标字符串记温度）、`max_tokens`、`reasoning_effort`、`options_enabled`、`options_generators`（按角色卡 id 记手动选过的生成器 id）。新建会话从这里取默认值，**不再查找最近创建的会话继承**；各参数/预设/端点/选项开关/选项生成器修改端点同步更新它。读改写给用户配置的入口是 `load_user_config` / `update_user_config`（后者在进程内锁里完成读-改-`_atomic_write_text`），不要绕过锁直接写。例外：建会话传 `save_user_config: false`（供外部 agent 测卡）时 `state.save_user_config = False`，初始值仍读用户配置，但创建及该会话后续所有偏好修改端点（预设/端点/参数/思考强度/选项/选项生成器）只改会话本身、不回写 `user_config`；回写统一经 `server._remember_user_config` 判断，`/fork` 复制 state 因此分支也继承。这类会话仍属于当前用户、正常出现在侧栏。界面保持透明：新建弹窗仅从 `GET /api/user_config` 预填预设（失效则回退列表第一项），没有独立配置页。
- 会话键 = `core.session_key(user, name)`，即 `"<user>/<name>"`（本地模式 `user=None` 时是裸名），落盘 `sessions/<user>/<name>/`。**API 路径只暴露裸名**，用户名只从 cookie 取——这也顺带避开 `%2F` 被 Starlette 解码成 `/`、`{name}` 匹配不上的问题。
- 会话名归一化（strip、`/`→`-`、空名自动命名）只在 `core.create_session` 一处。其它端点只定位已存在的会话，不自己造名字。
- 一切落盘走 `core._atomic_write_text`（同目录临时名 + `os.replace` + 每路径进程内锁）。不用它的后果是实测过的：同步端点跑在线程池里，两人同时写同一文件，每 1000 次约 39 次失败（Linux `FileNotFoundError`、Windows `WinError 32`）。
- `history.jsonl` 有进程内解析缓存（`core._HISTORY_CACHE`，按 `mtime_ns + size` 认文件）。读一律走 `load_history`：它返回**浅拷贝**（list + 每项 dict），调用方可以 append / pop / 改顶层键；写必须走 `save_history`，它写后立即失效。别原地改嵌套的 `options` / `rounds` 列表，也别绕过 `save_history` 直接写文件——那样要等文件时间/长度变化才失效。缓存有 32 MiB 总量、16 MiB 单文件上限，超了按插入顺序淘汰或干脆不缓存；`count_turns` 走只读视图，不再拷贝。
- 用户输入在 `_prepare` 时就落盘，助手块由 `_persist` 补。不要合并成「一轮结束才写」——进程被 kill 会丢用户刚打的那句话。
- `shell` 的解释器/版本/工作目录**只**通过预设宏 `{{shell_environment}}` 进入上下文（`shell.describe`，一行 `<shell_environment ... cwd="..." />`）。它由预设作者写进开头的 section，**整个会话只在开头渲染一次**（存进 `state.head`）：之后换解释器、改 `shell.path` 都不会改已开始的会话，要换新环境就重开会话。工具结果里只回 `<exit_code>` / `<output>`，不再重述解释器与 cwd。**不要再加回「实时环境通知」**：那套要往用户块 / 工具结果上挂元数据、按有效历史比较、压缩回滚后重判，牵连面比它解决的问题大得多。
- **上下文里没有「每次请求重渲的宏」**：`<preset_section>` 在会话开始时由 `core.ensure_head` 渲染一次，结果存 `state.head`（`[{role, content}]`），失效键 `state.head_key` 只看预设/角色卡文件签名、`opening_input`、`shell.path`；`build_input` 只读 `state.head` + history，不再碰 preset/card。`<preset_user_input>` 在用户块创建时渲一次，结果存 `entry.context`；`entry.content` 始终是玩家原文（前端显示、回滚、编辑都用它）。改 history 的代码别动这两个字段，重掷直接复用已存块。
- AI 图片：`images` 是**生成时冻结**的块级 ref→asset 映射；`edit_ai` 只改 `content`/`options`，**不重新快照**。前端把本地 image token 改写成 `/api/sessions/{name}/turns/{index}/image?ref=...`，后端只查该块 `images`，命中 302 到 immutable asset，查不到或 `error` 返回带 ref 路径的固定错误 SVG，绝不读文件。图片语法只认 `![alt](<path>)`；前端 marked token 与后端 `_IMAGE_RE` 必须对 ref 认定一致，别再给裸空格加兜底。
- 末尾是 user 块 = 可恢复状态（上一轮没写出来），前端据此把发送按钮变成「继续」并走 `/regenerate`。
- **assistant 块的 `rounds` 是这一轮模型做过的全部事情**：`[{"reasoning": "该轮思考（可空）", "text": "该轮说的话（可空）", "calls": [{"id", "name", "arguments", "result"}]}, ...]`，最后一个回合一定没有调用（收尾轮）：它的正文不单独存，`entry.content` 是所有轮正文的拼接，减去前面几轮的 `text` 就是收尾那段。一轮 = 一次模型响应，一轮里可以同时有多个工具调用。**线上工具循环（`llm`）与 history 回放（`core.build_input`）必须用同一个 `core.append_round` 拼**，调用 id 也得落盘——这是「线上最后那次请求 == 下一轮回放的前缀」的唯一保证，也是前缀缓存不白丢的前提。三条硬规矩：思考按轮存一份（这一轮没思考就用占位，绝不拿上一轮的顶上）；一轮的全部调用写在同一条消息上（不给每个调用复制一份思考）；轮内正文留在自己那一轮。**history 只有这一种形状，没有旧格式兼容**——旧会话（`tool_calls` + `reasoning`）直接不支持，别再加「按文本相等猜轮次」之类的回退；`edit_ai` 改过正文的块由 `_append_entry` 的「前缀对不上就整段算收尾轮」兜住，旧文字不会再喂一遍。
- **玩家的第一句就是「开局」**：新会话不带开局，前端把角色卡的 `<game_beginning>` 全文列成候选（`GET /api/sessions/{name}` 在 history 为空且没有开场输入时附 `card_beginnings`），点「立即开始」或「加入输入框」后作为输入发送。发送时存进 `state.opening_input`，由预设 section 的 `{{user_input}}` 渲染；它不落 history，所以首轮落盘后 history 以 assistant 块开头（和 `/start` 同形，`compact_cut` 已处理）。前端单独画「开场输入」块（可改，走 `POST /api/sessions/{name}/opening_input`），改它等于改前缀。**这是对话内容里唯一不进 history 的一块；再想加类似的 macro 前先问「能不能只靠 history 表达」。** 宏只有 `{{user_input}}`，没有 `{{game_beginning}}`：后者只是角色卡里的候选文本标签。

### 生成与并发
- 一轮生成跑在会话级后台任务（`_active[会话键]`）里，HTTP 与生成解耦：断开连接只中断转发，生成照旧跑完落盘；重连靠 `/stream` 重放事件（幂等，可多客户端同时接）。别把生成塞进请求生命周期。
- 生成与改会话（回滚 / 编辑 AI 块 / 换预设 / 改参数 / fork / 删除）互斥：这些端点必须是 `async def`，和 `_generate` 共用 `server._lock_for(键)`。`_generate` 在锁里完成「查 `_active` + `_prepare` + 注册」，所以没有「检查过了但还没注册」的抢跑窗口。**锁内不许 `await`**（会让出控制权），流式转发不持锁。
- 全局并发槽位 `_generation_sem` 控制同时打上游的生成数，多人同时发是排队。
- LLM 客户端按端点缓存（`llm._get_client`），正文 / 选项 / 压缩共用连接池；`_make_client` 返回的是「退出不关闭」的租约，进程退出由 `server` 的 lifespan 调 `close_clients()`。流式读到 `[DONE]` 后要把剩余字节 drain 到 EOF，连接才会回池——提前 break 会让下一次请求重新握手（`llm_transport` 里 `_drain_and_close` 负责这件事，上限 2s）。
- 失败也要落盘半截结果（正文或占位、已执行的工具调用、思考链）：已执行但整轮没跑完的调用由 `server._close_partial_round` 补成最后一个回合，否则世界状态改了、历史里却没有那几个调用。

### 工具与世界状态
- 工具失败一律**以错误文本返回给模型**，不抛异常中断本轮（参数不合法、工具未启用、配置缺失都如此）。
- 工具输出超长一律走 `app.text.truncate_middle`：保留头尾各一半，中间写明「省略 N 字符 / 共 M 字符」。不要再用「只保留开头」的截法——命令输出、网页正文、日志的结论与报错通常在末尾。新增上限时直接把原文交给它，别自己切片。
- `world_run` 无超时保护：必须经 `asyncio.to_thread` 执行；取消时用 `asyncio.shield` + `wait_for(WORLD_RUN_CANCEL_GRACE)` 等它跑完再抛。线程杀不掉，抢先取消会让 `abort_turn` / `commit_turn` 和还在改 `state` 的线程撞车。
- PTC 绑定函数是**同步**的（在模型代码里直接调用）。绑定名是保留名，模型的顶层 def / 全大写常量不能覆盖；切预设时由 `_reconcile_bindings` 原地替换并保留 state 与函数定义。
- 取某长度的世界快照必须用 `world._snapshot_at` 回退到「不晚于它的最近一条」。直接 `snapshots.get(str(n))` 会让开局前 / 未碰过 world 的轮次静默拿到最新状态，回滚失效。
- 新增一个工具要同步改四处：`core` 的 schema 与 `TOOL_NAMES` 白名单、`tools.execute_tool` 分发、`world._bindings_for`（PTC）、前端的工具块展示。工具的用法说明写在 schema 的 `description` 里（预设不再有 `{{respond_tool}}` 这种渲染入口）。

### 上下文压缩（/compact）
- **压缩后 history 就是上下文**，不是「history 原样留着 + 另存一份 summary」。摘要块是一条普通的 `{role: "assistant", content, compacted: true}`：`build_input` / 预览页 / 回滚 / 分支全都不需要知道压缩的存在。想加新状态前先问「能不能只靠 history 表达」。
- **切点必须落在 user 块上**（`core.compact_cut`），且只在 `history[-1]` 是 assistant 时才允许压缩。末尾是 user 块 = 上一轮还没写出来，压下去会把玩家刚打的字一起吞掉。
- **`world` 快照的 key 是历史长度，压缩后必须平移**（`world.remap_after_compact`，`new = old - cut + 1`，并补一条 key=1 的边界快照）。不做的后果不是「回滚不准」而是「下一轮 `_prepare` 的 `world.sync(name, len(history))` 把世界状态静默回滚到开局，再下一轮 `commit_turn` 的 prune 把之后的快照全删掉」。
- 摘要请求与选项请求同构：同一份 `TurnConfig`、同一个输入前缀的严格续写、非流式、只单独改输出上限。压缩期间用 `_active[mode="compact"]` 占位，锁内只做「查 + 注册」，LLM 调用在锁外，写盘前重新取锁并校验长度。
- 落盘顺序是「先摘要、再 fork、后改写」：摘要失败什么都不留；fork 在改写前，所以改写途中崩了还有完整副本。`core.fork_session` 支持任意 index，但 `/fork` 端点只放行用户块——位置约束属于面向用户的入口。
- 摘要块不能重掷：`_prepare` 的 regenerate 分支看到 `compacted` 就报错。`keep_turns=0` 时历史只剩摘要块，pop 掉它会 `world.sync(name, 0)` 清空世界状态。
- **摘要块成为最后一轮时（`keep_turns=0`，即 `cut == len(history)`），选项跟着搬到摘要块上**：压缩前末块已有 `options` 就直接沿用（同一段剧情的延续，重问一遍只换个措辞、白花一次请求），没有且开关打开才补问一次。补问失败记进 `options_error`，压缩本身照常完成。保留原文时末块还是原来那一轮，它的 `options` 原样留着，别拿摘要块去覆盖。`_prepare_options` 不认 `compacted`，所以摘要块天然支持「重新生成选项」，但前端只在它是末块时才给按钮。

### 前端
- 同会话刷新只走 `reconcileSession()` 按块 key 增量对账；整页 `renderAll()` 只在**切换会话**时用（已开始的会话滚到底，没开始的滚到顶部）。一轮结束优先用 `saved` 事件就地定稿，别重建 DOM——否则滚动位置、展开的 details、选区、编辑中的 textarea 都会丢。
- 一轮正常结束**不拉整份 history**：`saved` 事件自带落盘块（`entry`、`index`、本轮新写的 `user` 块），`applySavedEntry` 直接补进本地 `cur.history` 定稿。拿不到 `saved`（打断、断线后服务端才落盘）或索引对不上时才 `GET /api/sessions/{name}?history_from=N` 补尾部，`mergeSession` 拼到本地历史后面；整份 GET 只留给打开会话、切回前台对账、以及增量拼不上的兜底。改 `saved` 的字段要同步 `tests/test_session_sync.py` 和前端这三处。
- **唯一的例外是压缩**：摘要块替换整段历史，所有块的 key 都变了，`reconcileSession` 会把整棵树对错位，必须走 `selectSession` 整页重建。
- 每条流有 `sid` / `seq`，重连、对账、滚动前先校验，旧流不许写进新会话。
- 斜杠指令（`/compact`）在前端解析，不进 `/chat`——后端不该在正文路径里认命令。
- 空历史时输入框可用：输入非空 → `/chat`（首句进预设），留空点按钮 → `/start`（不带开局让模型自己起头），按钮文案随输入框在「开始 / 发送」间切换。开局候选与「开场输入」都不是 history 块：候选是一条提示 + 每个开局一个 `beginning:<i>` 块（只在 history 空、`opening_input` 空时出现，全文 + 「立即开始」/「加入输入框」），开场块 key `opening`（可改，走 `/opening_input`）；`attachTurn` 只在 history 非空时补画 user 块，否则会多出一个对不上账的 `user:-1`。没开始的会话 `renderAll` 滚到顶部，送出后强制贴底。

## 踩过的坑（改到相关代码前先看）

| 现象 | 原因与正确做法 |
|---|---|
| 一轮里多个 `function_call` 后 400（responses / deepseek-flash） | 每个 call 前要各自有一份 `reasoning_text`：第一份放该轮真实思考，其余用单空格占位（空字符串非法）。这条规则只在 `core.append_round` 里，别在别处手拼。 |
| 同一段思考在上下文里出现两遍 | 思考按回合存一份（`rounds[].reasoning`），某一轮没思考就用占位，**不许拿上一轮的顶上**；收尾轮也只挂它自己那份。回放照 `rounds` 重建，不再靠「文本相等」猜轮次。 |
| 模型把自己的正文读了好几遍 | 一轮说的话留在它自己那条 assistant 消息里（`rounds[].text`），收尾消息只写剩下的那段；`entry.content` 是跨轮拼接量，别整段按轮回放。 |
| 用过工具之后前缀缓存整段失效 | 线上循环和历史回放的形状不一致：拆分方式、调用 id、占位位置任一不同就从这里断开。两边必须共用 `core.append_round`，调用 id 必须落盘；`tests/test_round_replay.py` 用「线上最后那次请求 == 回放前缀」的对账用例守着。 |
| 抓不到思考链 | 字段依次 `reasoning_content`（deepseek 等）→ `reasoning`（OpenRouter 归一化）→ `reasoning_details`（结构化块，跳过 encrypted），按序取第一个有文本的；OpenRouter 会同时发前两个，所以不能合并。回传统一用 `reasoning_content`。 |
| `reasoning_effort: none` 直接发 `reasoning.effort = none` | OpenRouter 上部分端会 400（强制思考）。禁用思考一律发厂商私有的 `thinking: {"type": "disabled"}`（deepseek 官方、OpenRouter、kimicode 都认），直接并进请求体即可。 |
| 选项请求缓存命中率从 98% 掉到个位数 | 必须与正文共用同一份 `TurnConfig`（同 model / tools / thinking），且不加 `response_format`；别单独压低思考。指令放请求末尾，替换它不影响前缀。 |
| 页面上冒出假选项按钮 | 解析器只认行首 `-` / `*` / `•` / `·` 或编号，前言后记代码围栏一律丢弃，**不做宽松兜底**。失败会重发一次，仍失败则记 `options_error` + `options_raw`，正文照常落盘。 |
| 新建会话后前端找不到它 | 裸会话名里带 `/` 会被当成作用域前缀，会话落进 `sessions/<前半截>/`。归一化只在 `create_session`。 |
| 旧会话指向了另一个模型 | 端点身份 = `endpoints` **列表下标**，重排列表就会改掉所有旧会话的指向。 |
| 模型不知道解释器是 pwsh 还是 bash | 预设没在开头的 section 里写 `{{shell_environment}}`。工具结果只回 exit_code/output，事后不会补解释器与工作目录；要让它第一次就拼对语法，得写进预设。 |
| 会话中途换了解释器但模型还用旧语法 | 开头宏只在会话开始时取一次（`state.head` 冻结），换了解释器不影响已开始的会话；按 UB 处理，要换就重开会话。 |
| shell 超时后要等很久才返回 | 只杀解释器会留下攥着管道写端的孙进程，`communicate()` 要等它们退出（实测 1s 超时实际 5s）。超时要用 `taskkill /T` / `killpg` 杀整棵树，再 `communicate(timeout=...)` 收尾。 |
| Linux 上 shell 超时报 `TypeError: can't concat str to bytes` | `TimeoutExpired.stdout/stderr` 即使 `text=True` 也是 bytes（CPython 在 `_check_timeout` 里用 `b''.join` 构造异常）；Windows 上读线程没跑完、拿到的是 None，所以本地不暴露。超时路径统一走 `_timeout_text` 解码再拼。 |
| 模型跑 `cat` 或交互式命令时挂到超时 | `Popen` 继承服务进程的 stdin 会一直等输入；必须 `stdin=DEVNULL`，让这类命令立刻 EOF。 |

## 预设 / 角色卡 / 选项（作者契约）

- 代码只处理三类标记：`<preset_section role="system|user|assistant">`、`<preset_user_input>`、`<preset_options>`。其它 XML 标签都是预设的**内部文本**，原样发给模型。不要给新标记加语义，除非确实要改协议。`<preset_options>` 现在预设和角色卡都解析，且每个块必须带唯一 `name`（`<preset_options name="简洁">`）；缺名或同文件重名在加载时直接 ValueError，不做旧格式兼容。
- `{{...}}` 按 Python 表达式 eval（`core.render_template`）。固定宏 `game_setting` / `user_setting` / `user_input` / `shell_environment`，环境里另有 `random` / `time` / `math` / `datetime`。`shell_environment` 是解释器与工作目录的一行快照（`shell.describe`，如 `<shell_environment platform="win32" available="true" name="pwsh" version="7.5.2" syntax="powershell" cwd="...\games\久远之旅" />`；cwd 就是角色卡文件所在目录），要写进开头的 section 才能影响模型第一次拼命令；它随开头快照整个会话只取一次，中途换解释器不会变。`user_input` 在预设正文（section / `<preset_options>`）里是**开场输入**（`state.opening_input`，没发过就是空串；改它会重渲开头）；`<preset_user_input>` 块里的同名变量是**本次**输入，渲染一次后存进 user 块的 `context`，回放/重掷不再重渲。**没有 `game_beginning` 宏了**：角色卡的 `<game_beginning>` 只是前端「选择开局」的候选文本，进入上下文靠 `user_input`。严格模式：未知变量或求值出错直接 ValueError，不静默兜底。预设是本机可信文件，不是安全边界。
- `<preset_options>` 是选项请求的**完整指令**，格式要求必须由作者自己写清：一行一条、行首 `- `（半角短横线）、无合适选项只输出单独一行「无」、不要前言 / 后记 / 代码围栏 / JSON。代码不会在块外再补任何格式要求。块要放在 `preset_section`（卡里是 `<game_setting>` / `<user_setting>`）外。
- 选项生成器是**每会话**的具体选择，存在 `state.options_generator`：`card:<name>` / `preset:<name>` / `builtin`。默认优先级角色卡 > 预设 > 内置；创建会话时优先用用户配置里该卡手动选过且在当前预设/卡下仍存在的 id，否则用列表第一项，选定后写死，不提供「自动」。换预设时来自旧预设的选择一律回退到新默认并落盘（同名块内容也可能不同，**这种自动回退不回写按卡记忆**），卡/内置的选择不受影响、失效时才回退。手动切换生成器同时写入用户配置的按卡映射。选择失效时 `resolve_option_generator` 也回退默认，GET 会话返回生效项的 `options_generator` + `options_generator_label`。
- 切换生成器只改选项请求末尾那条 user 消息，**不进 history**，所以不会破坏正文/下一轮的前缀缓存；也不重 roll 已生成的选项。选项是否生成仍由 `options_enabled` 单独控制。
- 相关入口：`GET /api/sessions/{name}/options_generators`（列表元数据）、`GET .../options_generators/render?id=`（按需渲染完整提示词，失败返回 `error` + `raw`）、`POST .../options_generator {id}`（切换，会话锁内校验 id）。渲染与真实选项请求共用 `core.render_option_generator`，别在端点里另拼宏环境。
- 预设 frontmatter 的 `tools` 是白名单：顺序即 schema 顺序，未写默认 `world_run` + `read_file`，未知名字（含历史的 `respond`）直接 ValueError。`ptc: true` 时 schema 只剩 `world_run`，其余工具降级为程序内同步绑定。

## 安全与部署

- 工具能做的事 = 服务进程能做的事（`world_run` 执行任意 Python、`shell` 执行任意 shell 命令、文件工具收绝对路径）。**账号只发给可信的人**。
- `config.yaml` 含 API key 与明文密码，`chmod 600`。服务器上 `--host 127.0.0.1` 只让反代访问（uvicorn 已开 `proxy_headers`）。
- 部署件与运维步骤在 `deploy/`。
