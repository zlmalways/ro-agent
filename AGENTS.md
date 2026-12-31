# ro-agent 项目开发说明

开发前从项目根目录打开并读完 AGENTS.md，再阅读本次已获准的实施计划。本文合并项目开发入口、架构约定和 V5 设计基线，保留原 V5 第 1–16 节编号。工作与测试约定、第 1 节需求及第 3 节架构原则用于开发和审查。第 2 节说明旧协议的兼容依据。第 3–11 节的建议结构、接口和状态表，以及第 12 节的预期，均按设计阅读，已确认的后续决定及已核对的分支差异写在相应条款。第 13 节列待确认事项，历史成绩在文末按日期记录。实施业务变更、生产变更和机器人端操作仍须另行取得相应授权。

[工作与测试约定](#work) · [需求及分配](#requirements) · [架构与模块](#architecture) · [任务和指令状态](#states) · [断线、停用与重启](#recovery) · [验收场景](#acceptance) · [待确认事项](#decisions) · [修订与验证记录](#history)

<a id="work"></a>

## 工作与测试约定

- 使用中文沟通。架构、职责和验证按本文执行。
- 原开发任务获准使用 Superpowers 工作流程。先审核设计和实施计划，再逐任务按 TDD（先用测试说明预期行为，再实现）实施，并在宣布完成前验证结果。这次授权随该任务结束。新任务的执行方式由用户选择。
- 按已批准方案执行。已经决定的事项无需重复询问。产品政策、成本、兼容性和部署保障有实质选择时，按第 13 节确认。
- 旧仓库中可参考的协议与适配见第 2.4 节，独立装配和发布切换按第 14 节执行。
- 业务代码在特性分支或获准的隔离工作区实施。提交使用语义化前缀和中文说明，只提交属于本任务、已经验证且通过本任务验收的改动。推送、真机及生产操作须单独取得授权。
- 更新后的规格或计划须标明实际检查范围；历史审核不自动覆盖新版本。

### 数据库变更与备份

数据库迁移只增不改：已执行迁移及其校验值永久保留；新的结构或数据变更必须使用更高编号，并由启动流程一次执行、失败可重试；校验不一致时恢复旧文件，禁止修改指纹。

备份（含数据库克隆）须先由用户确认是否需要。用户同意后，确定范围、位置、所需空间和清理方式，再按确认的方案执行。结束时按下文的文件清理规则逐项确认、清理并核验，报告保留和残留材料。

### 真实测试与证据（项目规则于 2026-11-05 确认）

- 除破坏性测试外，测试必须在运行项目真实代码的真实平台实例上进行，走实际启动装配、接口、业务处理和存储链路。可以使用独立端口和测试数据库隔离数据，但不能用假平台代替真实平台。
- 不允许 mock 业务逻辑。不能用 fake、stub、monkeypatch 或预设返回值替换收包、切句、转写、模型规划、任务受理、调度、状态推进、持久化等实际处理；不能为了让测试通过而绕过这些环节。
- 只允许模拟测试数据，例如 WAV/PCM、文字指令、测试身份、地图、技能上报和机器人协议输入。构造的数据必须交给真实业务代码处理；不能把预先写好的转写、计划、任务状态当成平台实际产生的结果。模拟机器人回执只证明平台处理回执的行为，不证明真机执行成功。
- 只有破坏性测试才可考虑假平台或故障注入；执行前说明破坏对象、影响范围和隔离办法，按用户已确认的步骤执行。此例外不允许 mock 被验收的业务逻辑，也不能把假平台结果当成真实平台验收。
- 真实依赖不可用时，明确报告受阻或尚未验证，不得改用模拟业务结果宣称通过。汇报时列清实际运行的平台版本、测试输入、实际输出和未验证部分；历史使用业务替身的通过结果不等于满足本规则。
- 真实平台测试仍须遵守当次服务保护约定，不自动授权重启、切换或修改用户正在使用的平台。本规则的写入不授权批量改造历史测试；相关改造按用户确认的计划执行。本节优先于架构文档、历史设计、计划和测试说明中允许使用业务替身的旧约定。

本项目的协议模拟器和测试夹具只放在 tests/ 并明确标识。报告真实机器人验收时，要从实际页面提交任务，经实际平台、数据库和模型，由真实机器人执行并回报，在页面、平台记录和机器人记录三处核对。

### 临时调试与文件清理（2026-11-30、12-01 确认）

- 引入临时诊断、故障注入、一次性脚本、测试配置或接入代码的执行者负责完成收尾。执行者主动盘点、提出清理方案、跟踪用户决定并报告结果。
- 添加前先说明用途、文件位置、启用条件、影响范围、结束条件、验证方法和删除方式，取得用户批准后再加入。临时诊断使用独立且明确的开关，默认关闭；不能绑定正常业务开关而随日常功能自动启用。获准临时开启时，记录恢复方式。
- 结束时逐项列出拟清理的文件或目录、原因、对复现和后续使用的影响、需保留的材料。把测试输入、生成脚本、配置、预期和实际输出作为一套材料评估。用户明确确认后，再删除批准的文件及对应导入、调用、启动接线、参数、环境变量、配置、专用测试及依赖。只关开关、只留“以后删除”的注释或只删模块，都不能算作已清理。
- 临时日志和测试数据单独存放，文件名和内容标明测试。正式日志、用户数据、其他任务资料与本次材料分开。TEST 标记、可重新生成或测试结束，都不能作为直接删除的授权。
- 尚未取得清理决定时保留原文件，列出路径、保留原因、是否启用、影响和清理时点或条件。执行者须把是否保留交给用户决定，不能以“以后可能有用”或“排查是否结束不清楚”为由自行决定长期保留。正式功能与仍有用途的回归测试按实际归属保留。未经批准，不把临时诊断改为长期启用，也不宣称清理完毕。未获准保留且尚未完成清理时，必须向用户报告“任务尚未收尾”。
- 宣布完成前，核对本次改动和临时标记，搜索相关模块名、配置名及全部调用处，确认没有残留引用、启动失败风险或仍生效的临时开关。按实际影响验证清理后的正式链路；真实依赖不可用时明确标注未验证，不得用模拟结果代替。完成汇报必须写明已清理内容、获准保留项和未验证项。
- 发现历史遗留临时代码时，直接报告其位置、当前调用和启用情况，以及注释约定的清理条件；不能用来源不明或时间久远替代结论。清理范围按当次用户批准执行。

### Windows 测试与后台命令防卡死规范（2026-12-30 确认）

- **禁止在 PowerShell 中用 `pg_ctl ... start | Out-Null` 或 `Start-Process pg_ctl ... -Wait` 启动测试数据库**：Windows 下 `pg_ctl start` 拉起的 `postgres.exe` 子进程会继承父进程的管道/句柄，导致管道或 `-Wait` 无限阻塞，任务一直处于 `running` 且日志为空，后续 `pytest` 永远不会执行。
- **正确做法（隔离测试库跑 pytest）**：用 Python `subprocess.Popen([postgres.exe, "-D", pgdata], stdout=logf, stderr=logf)` 直接拉起测试数据库，轮询 `127.0.0.1:55441` 就绪后运行 `pytest`（传入 `RO_AGENT_TEST_DSN`），并在 `finally` 中调用 `pg_ctl stop -m fast` + `proc.wait()` 干净收尾。
- **后台命令必须设超时提醒**：任何预期会终止的命令（如测试、检查、迁移）都必须设置合理的 `NotificationTimeoutSeconds`（如 30–60 秒），并且对长输出命令使用无缓冲参数（如 `python -u`），发现日志长期为空或超时立即终止排查，绝不让任务静默挂死。

<a id="requirements"></a>

## 1 项目目标、已确认要求与适用范围

目标是建设通用机器人 Agent 服务：接收自然语言任务，生成完整计划，检查通过并获得必要授权后执行。计划保存在云端，逐步下发指令，依据机器人执行反馈推进，遇到问题组织处理。

| 编号 | 要求及适用范围 |
| --- | --- |
| R1 | Python 后端，FastAPI 接入；Agent 内部框架不预先指定 |
| R2 | 输入来自 Web 端或机器人端；首版支持文字与语音，通过外部 ASR API 将语音转成文字 |
| R3 | **先生成完整计划，检查通过后再执行**；不等于每次都必须人工确认 |
| R4 | **必须兼容现有 dlv/0，不修改机器人端协议**；机器人主动连接 Agent 服务 |
| R5 | 初版设计从一台机器人、一个任务起步，原要求把下一阶段的规模限定为不超过 10 台，预留分工、等待、交接能力。后来确认的分配规则为每台机器人同时承担一个任务，各台独立执行。多机协作和未来容量见 B8。 |
| R6 | 多个独立客户使用，客户数据、机器人和权限必须隔离 |
| R7 | Agent 服务维护能力资料与环境资料；实际机器人能力和执行事实仍须有可信依据 |
| R8 | 业务动作交给机器人；操作门禁等其他业务系统由机器人负责，云端不增加这些执行对象 |
| R9 | 故障发生时停止继续下发，保存真实结果；结果未知的动作不得盲目重发。原需求是恢复后核实实际状态，在授权范围内自动继续。对已经因错误、断线、停用或重启而结束推进的旧任务，当前实现不再下发下一步。迟到证据及相反终态按第 7.3、9 节分情形处理。 |
| R10 | 首版实现基线已确认：PostgreSQL、单运行实例、不引入消息队列中间件；业务任务可以在 PostgreSQL 中排队 |
| R11 | 追踪用户请求、计划、检查结果、指令及执行反馈；区分已生成、已下发、机器人已接收、动作已完成 |
| R12 | 尽量降低延迟，但没有已确认的毫秒级时限；不能为了更早启动动作绕过检查 |
| R13 | 同一机器人有占用时，符合条件的新任务按提交顺序等待；另一台合格机器人可以独立推进。原要求将对当前任务的补充归回原请求，不能串给别人的任务。当前模型用普通回复追问时，用户作答会在同一会话开启新一轮；旧任务仍处于等待澄清状态时，回答归回原任务。见第 7.1 节。 |
| R14 | 没有已有登录系统可复用，由本服务提供账号登录；账号创建与具体登录方式尚未确认 |
| R15 | 2026-10-15 确认，用户或成员停用时，取消受影响且尚未开始执行的排队任务，保留取消记录和历史，重新启用用户或成员后也不自动恢复这些任务。已开始或可能已下发的动作仍按真实证据处理。机器人停用的范围和结束原因见第 9 节。 |
| R16 | 机器人凭据失效后拒收反馈，默认未完成原因显示“机器人凭据失效”；无可靠终态的可能已发指令保持结果未知，不据此宣称停止 |

ASR 是语音识别；客户是需要独立隔离的组织或服务使用方，用户是提出任务的人。动作是机器人要完成的操作，指令是要求机器人执行动作的请求。执行单元是分配给一台机器人完成的一组步骤。

用户提供的说明案例是：“帮我去拿杯水”——移动到桌子边上，拿取水杯；不包含倒水或送回用户身边。它是检验通用流程的例子，不建立拿水专用模块，不将例子当成真机能力证明。

视觉、紧密同步的多机动作和跨客户协作仍超出初版已确认范围。机器人播报提示和结果已有后续确认。语音、部署与真机的验证范围见第 2.3、12、13 节。客户共享或专属部署尚待确认。单实例不能推出所有客户共用一个数据库，登记机器人数量也不能推出允许的并发数。

### 分配、网页受理与舰队查看

网页文字、已完成转写的网页音频及澄清回答，先保存输入并返回任务编号。HTTP 202 只表示已受理。新任务因机器人忙而排队时，页面显示排队状态；只有实际生成计划后才显示计划内容。任务受阻或失败时，通过任务查询显示实际原因。机器人语音轮次可等待本任务的规划提示。对话页和任务列表的停止操作都关联具体任务，迟到的模型结果不能复活已停止任务。

后台由 schedule_pending() 发起调度。先从本客户的有效连接中核实在线候选和绑定，排除停用、隔离及失效连接，再由 schedule() 检查占用和忙闲。占用属于其他任务时排除该机器人。本任务已有分配时固定原机器人，连接代次一致且忙闲等条件仍满足时复用原分配。忙碌或状态未知的机器人不能入选。仅剩一台空闲才分配；全忙排队、没有在线候选时阻塞、没有空闲且有未知时报告原因。多台空闲时报告无法唯一选机。已有计划固定机器人；等待 A 的任务不妨碍 B。多个尚未取得分配的合格任务竞争同一台机器人时，按提交顺序处理。选机与取得或复用 RobotAllocation（本任务对机器人的分配记录）在同一短事务完成。尚无计划时，提交后才调用模型；数据库写入失败要报告错误。关掉动作下发仍可生成计划。

舰队列表和详情取齐后统一刷新。等待、失败或资料过期时，旧资料标为历史，不显示为当前就绪；点选机器人只读详情。首次 hello 同一帧的字段使用同一接收时间；普通上报照常保存，已发未结束动作等待回执，准备下一条时再检查资料、时效和权限。

## 2 旧协议提供的兼容依据

本节的旧代码路径和来源声明指最初参考仓库，不是 ro-agent 当前目录；来源见[设计来源记录](docs/superpowers/specs/2026-10-12-ro-agent-context.md)与[协议来源](docs/protocol-provenance.md)。当前实现路径和数据事实见数据边界清单。兼容事实不代表真机验收通过；旧行为与需求冲突时只保留消息格式，不照搬行为。

### 2.1 机器人通信基线

必须保留 WS 路径 /api/voice/robot/ws、查询参数 robot_id，以及已有 x-robot-token 请求头的接入形式。不能要求机器人新增 customer_id、task_id、plan_id 或新认证消息。客户归属由服务端认证绑定确定，见第 5 节。

| 方向 | dlv/0 消息 | 核心内容及用途 |
| --- | --- | --- |
| 机器人端 → Agent 服务 | hello | robot_id、capabilities、skills；可有 executor、busy_cmd_id，建立命令连接能力快照 |
| Agent 服务 → 机器人端 | command | type、skill、args、cmd_id，下发一个动作 |
| 机器人端 → Agent 服务 | cmd_status | cmd_id、state；可有 detail、error_code，报告对应指令的状态 |
| 机器人端 → Agent 服务 | readiness | 就绪快照；可有 waypoint_names、brain_skills、busy 等已有字段 |
| 机器人端 → Agent 服务 | telemetry | battery、location、observed_at 等测量信息 |
| Agent 服务 → 机器人端 | cancel | type、cmd_id，请求取消；发送成功不证明机器人停止 |

cmd_status.state 已定义 pending、running、succeeded、failed。仅 succeeded 和 failed 是旧协议的终态。新云端可以保留中间状态和证据，但不能要求机器人一定按顺序发送每个状态。

dlv/1 的 accepted、progress、cancel_ack 等消息只是预留声明，当前运行路径没有接入。不得启用 dlv/1，不得新增“查询指令历史”消息来补恢复缺口。

建立连接后保留现有 ready 消息：
```json
{"type":"state","state":"ready","protocol":"dlv/0","robot_id":"<连接的 robot_id>"}
```
有效 hello 注册完成后保留命令连接 ready 消息：
```json
{"type":"state","state":"ready","channel":"command","robot_id":"<hello.robot_id>"}
```
尖括号表示来自已核实数据的占位说明，不是可以发给真机的取值。hello.robot_id 必须与连接查询参数一致，并属于认证绑定允许的标识。首次不匹配时拒绝注册。在已登记的有效命令连接上重复上报时，若标识不匹配，当前接入层拒绝该帧并关闭连接，断开后按第 9 节处理。

### 2.2 动作词表不是实际技能清单

旧项目的协议定义来源为 src/domains/robots/dlv_schema.py。V5 设计由启动装配据此提供业务层使用的 ActionCatalog（动作目录），按第 14 节追踪原定义，避免手写第二套词表。下表及别名、就绪条件说明协议和设计范围。当前部署入口只注册 move_to 和 vla_skill。旧协议中的其他动作通过这份部署配置规划时，首先会受到动作目录限制。即使在别的装配中将其列入目录，验证器在词表、许可、上报及参数均通过后仍会报 ACTION_GROUNDING_UNAVAILABLE（没有核实动作依据的规则）。[部署入口](src/robot_agent/deployment.py) · [计划验证](src/robot_agent/domain/validation.py)

| 分类 | 动作与必需参数 | V5 设计处理 |
| --- | --- | --- |
| 导航 | move_to(location) | location 必须解析为机器人实际支持的导航路点 |
| 具体操作技能 | vla_skill(skill_id) | skill_id 来自该机器人上报的 brain_skills，经服务端能力与权限检查后使用 |
| 其他机器人动作 | deliver(object, person)、look_at(target)、capture_image()、wait(seconds) | 只有真实能力资料与机器人声明均支持，且授权允许时才可执行 |
| 兼容旧记录 | grasp、place、pick、press | 不生成到新计划；旧记录如何迁移另行设计，不自动恢复执行 |
| 机器人管理操作 | list_waypoints、save_waypoint | 不进入用户任务规划动作集；本稿不新增其调用入口 |
| 旧云端代办 | speak、deliver_artifact、notify_requester | 不作为机器人 command 下发，也不自动纳入本次业务范围 |

在旧协议与 V5 设计中，handover 是 deliver 的已有别名。内部使用协议定义的规范名称；下发时选择机器人已声明且协议允许的名称：声明 deliver 则用 deliver，仅声明 handover 则使用已有别名映射，不凭空改动作名称。

有效能力必须同时满足：服务端当前业务许可允许、机器人声明支持、具体技能目录能够确认。旧机器人没上报 skills 时不能推断“支持全部”；新云端应报告 CAPABILITY_UNKNOWN，等待核实。

readiness 中的技能和路点只能用于核实或收窄能力，不能扩大权限。busy=false 或 telemetry.location 看似正确，不足以证明某条指令完成。

V5 为协议动作规定的执行前检查使用同一快照中的就绪字段：move_to 要求 nav_server_ready=true；vla_skill 要求 brain_server_ready=true 且 brain_engine="ready"；属于协议 REAL_SKILLS 的其他动作要求 skill_server_ready=true。其他动作必须有经核实的就绪判断配置，否则阻塞。

每个必要就绪字段保存对应证据的服务端 received_at 和 connection_generation；执行时要求来自当前有效连接且未超过经评审配置的新鲜度上限。快照重建、无关 telemetry 或其他字段更新不能刷新该字段的证据时间；新连接不能沿用旧连接的就绪证据。必要字段缺失、过期或值不满足条件均阻塞。这里沿用既有消息字段，不增加机器人消息，也不假定真机上报周期。

旧 wait 动作上限是 240 秒。它不是任务总超时。实际指令超时值由配置决定并需验证，不能把旧路由默认值当作用户响应承诺。

### 2.3 语音连接也属于兼容范围

同一路径既有语音连接也有命令连接；不能将所有消息都解释成 command。接入模块每条 WS 连接仅有一个读取循环，按已识别的连接用途分发。

- 语音上行：audio.pcm_b64 为原始 16 kHz 单声道 PCM；segment.wav_b64 为已分段 WAV。保留现有字段解析，不要求客户端换消息格式。
- 原始音频经分段后进入统一输入处理模块；ASR API 返回的最终文字才参与任务规划，中间识别结果不触发动作。
- member_id、guest_id、confirm_speaker、woke 等客户端字段是输入提示，不授予身份或权限。是否采用声纹身份来源、唤醒规则以及谁可发起任务，见 B2、B4。
- 旧语音交互是半双工：播报期间闭麦，interrupt 不代表任务取消，也不能实现动作急停。语音 stop 消息用于停止播放，不等于 cancel 指令。
- 保留 thinking → meta／可选 audio → done → idle/error 的语音轮次封装；成功、拒绝和异常路径都必须结束轮次，防止机器人持续闭麦。meta 使用现有 transcript、awake 字段；done 保留 text、reply、transcript、robot_id、is_question、expects_reply、play_secs 以及现有身份结果字段。身份未确认时不得填入虚构成员。
- README 后续记录已确认机器人播报提示／结果，并有 TTS 增量代码；正式装配、外传、重复输入和完整旧客户端兼容仍待验收。不得伪造音频或物理成功反馈。
- 原有机器人 HTTP 语音降级入口已有后续实现记录；旧客户端的完整兼容及正式环境覆盖仍须按 B4 核实，迁移时须明确处理兼容范围，不能静默删除旧入口。

语音轮次代表一次输入与回答，不代表整个物理任务。不得一直保持 thinking 等待机器人执行完整任务。命令连接的注册不应依赖 ASR 或语音播报服务可用。

### 2.4 可复用代码与不能照搬的行为

| 来源 | 用途 | 注意事项 |
| --- | --- | --- |
| src/domains/robots/dlv_schema.py、primitives.py | 协议动作、能力和别名定义 | 使用实际 skills 与 brain_skills 过滤，不把全局词表当真机目录 |
| src/api/routes/voice_ws.py、robots/ws_registry.py | WS 消息字段、接入格式和路由 | 仅参考兼容格式；客户绑定、业务分发按本规格重做 |
| src/domains/robots/ws_driver.py | command、cmd_status、cancel 的编码处理 | 不沿用“断线直接失败”或“重连 busy 就取消”的恢复行为 |
| src/domains/voice/asr.py、_doubao_asr.py | 旧 ASR 接口与豆包 API 适配 | 本地 Qwen 与外部 API 要分开标识；旧实现中的 fake 分支仅供溯源。实际开发与验收遵守文首测试规则。 |
| src/llm/base.py、openai_client.py | 已有大模型调用接口 | 原评审时尚未选定提供方；后续部署记录见文末；不复制与机器人任务无关的旧业务 |
| pyproject.toml、docker-compose.yml | Python 依赖及 PostgreSQL 基础 | 不因已有 pgvector 就认定新服务需要向量检索 |

实际机器人登记、技能、供应商和正式配置须另行核实。开发使用脱敏、隔离的输入，README 示例不能证明生产配置，不擅用生产秘密联调。

<a id="architecture"></a>

## 3 模块与建议代码位置

本节先列代码审查原则，再列原职责示意。ro-agent 已有 src/robot_agent 包，但实际文件、实现差异和当前接线应查数据边界清单及源码，不把示意当完整文件索引。独立装配、允许引用的旧代码及切换前检查统一见第 14 节。

### 开发和审查采用的八条原则

按相同的功能、安全、恢复和兼容范围比较方案，计入理解、修改和运行成本。文件少、类少、代码短或使用某个框架都不足以证明更合适。示例中的对象和接口表示职责，一个职责不必对应一个类、文件或服务。遇到冲突先报告证据，再在已批准范围内处理。这些原则用于开发和审查，现有实现是否符合须另行验证。这些原则不授权改协议、删旧功能、迁移数据或放宽权限。

**1. 业务规则只写一次。** 新增功能先说明要解决的需求、负责业务决定的模块和调用入口。语音模块处理音频，文字和语音共用任务受理、规划和授权规则。检查修改能否同时作用于两个入口；有实际差异时用明确的参数或策略表达。职责不同的决定分开维护。

**2. 隐藏易变细节。** 模块只公开稳定且必需的输入输出，按职责和变化原因划分。协议编码、第三方 SDK、表和缓存留在对应模块；禁止循环依赖和直接访问其他模块的私有状态，例如任务核心不能读取驱动的 `_pending` 或 `_readiness`。新增接口要说明隔离了哪项依赖或规则；不得把流程里的每一步机械拆成一层。模型、语音识别或机器人传输换实现时，逐项说明跨模块改动的业务原因。仅更换传输实现应保持权限和合法状态转换不变；协议语义改变须评审。

**3. 分清接入、业务决定与外部操作。** 接入负责认证、解析与响应；业务代码判断计划、权限、状态；适配器访问模型、数据库和机器人；启动入口负责装配。循环依赖的计划被拒、结果未知不得下发下一步等纯规则可脱离 Web 框架、数据库驱动和机器人连接独立调试。路由不能自行把任务写成成功，存储不能自行决定重试。事务与通信另走实际链路验证。

**4. 同一执行事实只有一个写入负责人。** 成功回执先关联原指令。首次有效成功在同一事务中记下动作结果。是否将该步计入任务的已完成步骤、是否允许下发下一条指令，分别按第 7.2 节处理。重复回执不重复计步。任务已停止推进时，迟到回执不得触发下一步；相反终态另按第 7.3 节登记争议和判断隔离范围。页面、缓存、通知和自然语言报告都读取持久记录，审计与业务记录能按编号关联。页面进度条走完或内存里的异步操作结束，都不能代替可用于恢复的持久证据。

**5. 模型提议，代码核实和执行。** 模型理解需求、提出澄清或候选计划，不能直接操作机器人或修改结果。身份、权限、计划依赖、真实技能、路点、参数由代码核验。即使模型能写出“去桌边拿杯”，候选无效、缺少依据、权限被拒或授权不可用时，根据该候选下发的指令数必须为零。所有输入渠道走同一受控入口。

**6. 区分任务和物理动作。** 未发送、可能已发、接收、成功、失败、结果未知分别记录。对发送前后故障以及重复、迟到和相反的回执，分别写明前置状态、可用证据、合法变化和用户可见结果，再对照第 7–9 节处理。断线、超时、取消、重启和人工介入一律遵守同一套证据与状态规则，不能在异常分支里重发、改写终态或绕过授权。物理动作无法靠回滚数据库撤销。取消写入、程序重启或任务结束都不能证明机器人已经停下。

**7. 用当前需求检验复杂度。** 新层次、接口、插件、队列或服务必须说明现有问题、收益和成本。同等保障下优先采用能满足当前需求的简单实现。如果唯一理由是将来可能用到，就推迟引入。为隔离外部依赖或验证接口，可以在只有一个生产实现时设置边界；不因代码形似合并不同业务。每台机器人独立推进，不提前引入多机择优、自动换机或协同调度。独立项目、单体或拆分服务都要说明需求和成本。评估简化方案时，已确认的客户隔离、权限、持久化及故障恢复保障都要保留。

**8. 用场景说明设计取舍。** 写清触发条件、涉及的模块、预期行为和证据。在同等正确性、安全性与恢复保障下，再比较复杂度、延迟和成本，明确性能与可用性目标，用证据验证。小改动可在现有说明中写清。例如，仅更换语音识别供应商时，验证任务核心和指令状态规则保持不变。数据库故障时，验证平台不会下发未登记的指令。结果报告应能追溯到具体机器人、指令与回执。验证正常路径、直接关联及高风险故障；区分模拟、正式部署及真机证据，标明未测范围。

### 提交方案与审查改动时的最小检查单

- 需求与职责：这次实现什么需求，业务决定由谁负责，哪些入口复用它？
- 边界与依赖：公开契约是什么，有无私有状态访问、循环依赖或无必要的跨域调用？
- 状态与证据：事实记录在哪里，谁能更新，重复、故障和恢复是否保持一致？
- 复杂度与权衡：增加的机制解决什么当前问题，付出什么成本，有无更简单的可行方案？
- 验证与范围：用了哪些行为或变更场景，有什么实际证据，哪些仍未验证？

### 建议目录与依赖方向

```text
src/robot_agent/
├── app.py                     # 应用工厂和启动装配
├── config.py                  # 配置读取与缺失检查
├── api/
│   ├── tasks.py               # 新增任务、澄清、查询、授权决定入口
│   ├── robot_ws.py            # 保持 dlv/0 路径的唯一 WS 读取循环
│   └── resources.py           # 能力资料和环境资料管理入口
├── application/
│   ├── input_service.py       # 文字／语音归一化
│   ├── task_service.py        # 唯一任务用例入口，组织事务、队列与状态落库
│   ├── preflight.py           # 编排验证与授权，返回检查依据，不修改执行状态
│   ├── executor.py            # 指令准备、一次下发、反馈归约与恢复核对
│   └── resources.py           # 资料版本维护与快照读取
├── domain/
│   ├── models.py              # 第 4 节对象及状态
│   ├── validation.py          # 动作、依赖、参数、事实依据检查
│   └── transitions.py         # 第 7 节合法状态变化
├── ports.py                   # 第 5 节接口，不依赖具体网络或数据库库
├── adapters/
│   ├── identity.py            # 身份来源与客户／机器人绑定
│   ├── asr.py                 # 外部 ASR API
│   ├── llm.py                 # 大模型 API
│   ├── dlv0.py                # 已有消息编码、解析及连接管理
│   └── postgres.py            # PostgreSQL 事务及存储接口
└── runtime.py                 # 进程生命周期、所有权与唤醒，调用任务用例
tests/robot_agent/             # 契约、状态、事务和接入测试
```

“接入层”调用 application；application 使用 domain 和 ports；adapters 实现 ports；app.py 连接具体实现。domain 不导入 FastAPI、网络或数据库库。模型生成文本不能直接调用 dlv0.py。

### 3.1 各模块负责什么、不负责什么

文件名是建议，下面的职责与调用约束才是契约。内部协作可以使用函数和数据对象，不给每个模块都加一层 Port、注册器或独立服务。

| 模块 | 负责 | 不负责 |
| --- | --- | --- |
| api/tasks.py、input_service.py | 认证上下文、文字／音频归一化，调用同一个 TaskService | 不复制计划、授权、状态推进规则 |
| TaskService | submit、answer、decide、cancel、dispatch_next、on_robot_event、recover 等用例；组织一次完整事务和用户视图 | 不编码协议、不解析模型供应商响应、不实现每种动作 |
| Preflight | 组合 domain 验证、Resources 快照和 PolicyPort，返回检查／授权记录及服务端证据 | 不自建状态机、不写 Command、不发送指令 |
| Executor | V5 将准备、反馈、恢复核对和已提交指令的一次发送归在此处。当前分支中，Executor 准备指令、处理反馈，由 TaskService 调用机器人接口发送（见第 16.2 节） | 不受理用户新任务，不直接改任务目标，不建立第二个调度器 |
| domain | 数据约束、合法变化与结果归约；输入事实得到变化集合或拒绝原因 | 不访问网络、SDK、数据库，不自行猜测事实 |
| Resources | 资料版本维护、来源核实、快照读取 | 不因机器人声明或模型文本扩大权限 |
| adapters/dlv0.py | V5 将命令连接、代次、协议编解码、单读取循环、输出映射和最终写入门列在此项。当前分支由 api/robot_ws.py 为每条连接运行唯一的读取循环，按用途分发。命令适配器登记连接、解析收到的帧、分派回执与观察、把关并执行指令的网络写入 | 不另起读取循环，不决定任务完成、不重试动作、不直接更新任务表 |
| adapters/postgres.py | 客户范围内事务、条件更新、唯一键、锁与持久化 | 不自行决定业务状态或执行网络操作 |
| runtime.py | 获得／失去进程执行权、启动与关闭、唤醒任务用例 | 不选另一套队列；启动只调用任务用例结束旧任务，不把重启当动作停止 |

api/resources.py 与 application/resources.py 分别是接入转换和资料业务，不因同名而合并。PlanValidator 是 domain 验证函数／对象；PolicyPort 是政策依赖接口；Preflight 组合二者，不能代替或复制它们的规则。恢复入口归 TaskService，证据核对归 Executor，合法变化归 domain；若实现太长可以抽内部辅助文件，但不能形成新的决定权或状态副本。

### 3.2 谁能决定与持久化状态

TaskService 是任务类写用例的唯一入口，不是把所有算法堆进去的万能服务。它在同一 Store 事务中读取客户、版本和占用，调用 domain／Executor 得到变化集合，再通过受限事务接口落库。下面的“写入负责人”表示用例所有权，SQL 由 PostgreSQL 适配器执行。

| 记录 | 决定来源 | 唯一写入负责人 |
| --- | --- | --- |
| Task、Clarification、Plan、ExecutionUnit、执行槽 | domain 的合法变化；计划由 Planner 返回候选，经 Preflight 核实 | TaskService 相应任务用例；计划采纳后不可原地改写 |
| Command、关联的 RobotEvent、TaskEvent | 反馈用例由 Executor 核对指令、domain 计算结果；受理、规划、审批等用例产生各自的任务事件 | TaskService 的相应用例在同一事务保存业务记录和对应任务事件。下发、反馈和恢复涉及的指令及反馈记录也由相应用例保存 |
| ValidationRecord、AuthorizationDecision、ApprovalEvidence | Preflight 和 PolicyPort 给出校验与授权判断，批准用例核实审批者和计划版本 | TaskService 在计划采纳、审批复查及下发前检查的相应用例中保存判断依据；用户提交审批时由审批用例在同一事务保存审批结果及对应记录。有效的人工批准在此保存批准证据，拒绝保留原因 |
| RobotBinding 归属与凭据许可、ResourceVersion | Resources 与身份管理的已授权维护规则 | 资料／绑定维护用例；不开放任意客户字段更新 |
| RobotBinding 证据冲突隔离与 Task.result_disputed | 第 7.3 节冲突规则 | TaskService 反馈事务；不能由后台清理、重连或普通资料更新解封 |
| ra_runtime_owner | 第 8 节固定主机运行所有权规则 | Runtime 的专用系统接口；不能修改客户任务／指令状态 |

当前分支按消息用途分发。cmd_status（指令回执）交给 TaskService.on_robot_event，核实来源并关联原指令后，才能在反馈事务中更新该指令的执行结果。无法关联的回执按第 7.2、7.4 节处理。readiness、telemetry 和同一有效连接上身份匹配的重复 hello 交给 on_robot_observation（机器人状态上报入口）。观察不能证明某条指令成功或失败。忙闲上报发现未登记的执行时，任务服务按第 9 节隔离机器人并阻塞相关任务。V5 要求事务提交后才发事件通知，遗漏的通知可凭事件序号补查。当前网页能补查哪一轮，见第 6 节“返回路径”。TaskEvent 用于展示，不因重放记录而再次操作机器人。

TaskService 可以依赖 Executor，Executor 不能反向调用 TaskService。Executor 的 apply_event 等方法只返回包含指令、步骤和任务结果的变化集合；不先提交 Command 再通过回调提交 Task。用户取消、下发标记、反馈与绑定隔离采用统一锁约定：V5 的单槽方案先锁部署执行槽，核实相关任务集合，再按稳定 ID 顺序锁任务、执行单元／指令和绑定。迁移 0009 将任务占用细分到机器人；在对应事务中核对分配、相关任务集合与锁顺序，部署所有权和单台机器人占用分别处理。所有相关写入口必须遵守同一约定；不能先锁旧任务，再在迟到冲突分支反向锁下一任务。最终锁范围与隔离级别由 PostgreSQL 集成测试验证，不能仅凭内存单线程证明原子性。

### 3.3 外部接口少，内部协作直接

Port 只用于确实需要隐藏的变化：身份／政策来源、ASR／LLM 提供方、RobotPort、Store。TaskService、Preflight、Executor 和 domain 通过内部函数或对象协作，不实现通用插件发现、服务定位器、事件总线调度或多 Agent 编排。启动装配只注入组件；运行上为一个应用实例，并非每个文件一个微服务。

## 4 内部数据契约

以下是本稿提出的内部格式，不发送给机器人。ID 使用不透明字符串；新内部实体 ID 建议 UUID，时间保存 UTC。所有业务持久实体都携带 customer_id，业务访问从已认证上下文取得 customer_id，而非信任请求或大模型传值。第 8 节的部署运行所有权是系统级元数据，不属于业务租户数据，不向客户 API 暴露。

| 对象 | 必需内容与约束 |
| --- | --- |
| TrustedContext | customer_id、actor_kind(user/robot)、actor_id、认证来源、授权检查所需引用；由 IdentityPort 创建，普通业务输入不能构造可信身份 |
| TaskInput | request_id、channel(web/robot)、text、source_ref；text 非空；source_ref 关联录音处理记录或连接轮次，但不是身份依据 |
| Task | task_id、customer_id、actor、goal_text、state、reason_code、version、active_plan_id、result_disputed、created_at、updated_at；version 用于并发更新检查；result_disputed 独立表示结果证据存在争议，不重开终态任务 |
| Clarification | clarification_id、task_id、question、required_slots、state(open/answered)、answer_ref；回答只能用于所属任务 |
| ContextSnapshot | snapshot_id、客户、能力版本、环境版本、robot_binding_id、机器人连接代次、skills、brain_skills、waypoint_names、readiness、readiness_evidence、observed_at；readiness_evidence 按字段记录 received_at 与 connection_generation，observed_at 不能替代证据时间；不含其他客户数据 |
| Plan | plan_id、task_id、revision、outcome、steps、snapshot_id、validation_id；获准版本不可原地覆盖。V5 候选字段与当前回复格式的关系见下表后的说明。 |
| PlanStep | step_id、action、args、depends_on、source_refs；source_refs 由服务端在接地检查后产生，关联能力／环境版本及条目；模型不得提供可信证据或身份字段 |
| ExecutionUnit | unit_id、task_id、plan_id、robot_binding_id、state、next_step_id、version；首期每个任务一个执行单元，在绑定的机器人上串行完成步骤，不限制别台执行自己的任务 |
| Command | command_id、unit_id、plan_id、step_id、attempt、wire_robot_id、wire_skill、wire_args、dispatch_state、outcome、dispatch_generation、owner_run_id、evidence_conflict、created_at、sent_at、receipt_observed_at、finished_at、version |
| ValidationRecord | validation_id、客户、task_id、plan_id、可选 step_id、检查项及结果、资料版本、规则版本、检查时间；由 Preflight 产生；计划采纳、人工审批复查和下发前检查分别由 TaskService 在对应的事务中保存（见第 3.2 节） |
| AuthorizationDecision | decision_id、客户、actor、task_id、plan_id、可选 step_id、base_result、effective_result、理由、策略版本、approval_refs；结果取 allow/deny/require_confirmation/unavailable，不可用不等于允许 |
| ApprovalEvidence | approval_id、客户、task_id、plan_id、plan_revision、scope、approver_id、policy_version、issued_at、expires_at、revoked_at；scope 由服务端确定，调用者不能自行批准超出范围的步骤 |
| RobotEvent | event_id、客户、robot_binding_id、connection_generation、收到时间、type、cmd_id、state、经白名单保留的详情；原始密钥和任意大体积内容不落日志 |
| TaskEvent | task_id、递增 seq、event_type、当前 task_version、对该用户可见的摘要；用于进度查询，不驱动另一个执行状态副本 |

这些对象是需要表达的业务信息，不是一对象一服务、一对象一表的要求。Clarification 可以属于 Task；PlanStep 可以属于不可变 Plan；ValidationRecord、AuthorizationDecision 与 ApprovalEvidence 可以存入带 kind 和严格约束的 ra_decisions。不得因合表而失去审批范围、外键、版本或不可变证据。V5 原设计用首版 ra_units 的单行记录指令归属和机器人占用。当前分支用 ra_units 记录执行单元和指令归属，机器人占用由第 8 节的分配记录约束。首期不实现同一任务跨机分工，执行单元不得额外维护另一套 Task 或 Command 已有事实。Task.state 是用户任务的权威状态；执行单元进度是同一事务内更新的恢复游标，页面不再以它推导另一套任务状态。

能力资料包含已核实技能 ID 的业务含义与来源，环境资料包含可验证的目标、导航路点映射和来源。机器人允许动作与客户授权政策属于业务数据，协议参数结构属于代码契约，不在资料表中复制另一套动作定义。完整分类见数据边界清单。资料不因 hello 自报而扩大授权；带时间的状态观察不保证永远等于当前物理情况。

### 候选计划格式

V5 初稿设计了三种返回，保留如下供协议溯源。当前仓库的模型输出定义见本节示例下方。
- plan：完整 steps；不得夹带未完成步骤或待确认目标。
- clarify：question 与 required_slots，steps 为空。
- unsupported：reason，steps 为空。

V5 候选步骤格式示例（只示意步骤字段）：
```json
{
  "outcome": "plan",
  "steps": [
    {"step_id": "s1", "action": "move_to", "args": {"location": "<候选导航路点>"}, "depends_on": []},
    {"step_id": "s2", "action": "vla_skill", "args": {"skill_id": "<候选技能ID>"}, "depends_on": ["s1"]}
  ]
}
```

尖括号中的示例值不能直接下发。所有获准动作都经过同一验证器，不硬编码拿杯技能，也不按输入里是否含“水”选择流程。当前模型用 outcome（回复类型）区分 plan、reply 和 unsupported。需要追问时用 reply，把问题写入 text。模型提示要求每次返回 outcome、text、steps、question、required_slots、reason 六个字段。reply 的 steps、required_slots 应为空数组，question、reason 应为空字符串。旧回复类型 clarify 已停用。relay（使用严格格式的模型接口）在请求中把六个字段全部列为必填，并将步骤动作限定为 move_to 和 vla_skill。另一条接口只要求返回 JSON 对象，再由程序解析。例如，只有 outcome=reply 和非空 text 的普通回复也能被解析，其余四个字段取空值。候选步骤还须通过服务端的动作、技能、路点和授权检查。[模型请求格式](src/robot_agent/adapters/llm.py) · [回复解析](src/robot_agent/domain/models.py)

模型只提出上述候选；即使提示词列出了合法技能和路点，输出仍是不可信输入。Preflight 用受限快照核对 ID、语义、参数与依赖，生成验证后的 PlanStep.source_refs 和 ValidationRecord，由 TaskService 在所属事务保存。无法一一核实时澄清或阻塞，不能静默替换用户目标。任务输入或模型候选夹带 source_refs、customer_id、approval、validation_result 等保留字段应拒绝；不能把模型填的引用直接当作服务端依据。资料维护 API 可接收来源标识，但仍须核实，不能等同于模型候选的可信执行证据。

验证要求：step_id 唯一、依赖存在且无环；首版完整步骤按链式依赖串行执行；action 必须在允许的机器人动作集合；参数符合统一动作定义；技能 ID 和导航路点属于当前机器人且有资料依据；不得出现模型指定的客户身份或绕过权限的字段。限制计划长度及文本大小的值由配置给出，不在业务代码写魔法数字。

全局动作词表、服务端许可、机器人声明和实际就绪条件分别核对。V5 原设计把机器人离线或缺少快照归为 BLOCKED / CAPABILITY_UNKNOWN（受阻，能力未知）。当前实现按发生阶段记录原因。新任务选机时没有在线候选，记录 BLOCKED / NO_ONLINE_ROBOT（受阻，没有在线机器人）。若已进入模型候选计划校验，快照中缺少机器人绑定标识或技能清单，则报 CAPABILITY_UNKNOWN。未读到清单时，不能推断机器人支持哪些动作。[选机规则](src/robot_agent/application/scheduling.py) · [候选计划校验](src/robot_agent/domain/validation.py)

## 5 模块接口及拒绝规则

下表列 V5 设计的接口职责、输入输出和拒绝规则，domain/models.py 是设计中的类型定义位置。当前分支已核对的不同做法在相应条款标出。所有接口都须按客户隔离访问。

| 接口 | 输入 → 输出 | 失败规则 |
| --- | --- | --- |
| IdentityPort.resolve_web | 已有 Web 身份凭据 → TrustedContext | 缺失或无效返回 UNAUTHENTICATED；认证源未配置返回 IDENTITY_UNAVAILABLE |
| IdentityPort.resolve_robot | x-robot-token、query robot_id → TrustedContext + RobotBinding | 必须核对凭据允许的客户和机器人标识；不从 hello 创建客户身份 |
| ASRPort.transcribe | 已确认可传递的音频片段 → text + provider_ref | 无配置、超时、空识别结果显式返回错误，不回落 fake |
| InputService.normalize | TrustedContext + 文字／音频 → TaskInput | 原始音频仅在允许范围内处理；文字进入同一后续流程 |
| ResourcesPort.snapshot | TrustedContext + 任务目标／机器人范围 → ContextSnapshot | 缺资料可澄清；缺真实能力或就绪信息则 BLOCKED |
| PlannerPort.plan | goal、已回答问题、ContextSnapshot → CandidatePlan | V5 设计中格式错误报 PLANNER_INVALID_OUTPUT。当前分支对可纠正的模型输出错误按下文处理；自由文本不能作为动作下发 |
| PlanValidator.validate | CandidatePlan + Snapshot + ActionCatalog → 验证后步骤／服务端 source_refs + ValidationRecord | 纯业务检查，不调用网络或写状态；不支持或缺依据的步骤不进入获准计划 |
| PolicyPort.evaluate | TrustedContext + 操作 + 计划／步骤 + 服务端读取的 ApprovalEvidence → AuthorizationDecision | 按下文组合当前政策与批准证据；历史批准不能覆盖当前 deny 或 unavailable |
| TaskService.submit / answer / decide / cancel / dispatch_next / on_robot_event / recover | 可信调用上下文和对应请求／事件 → TaskView／事务结果 | 唯一任务写用例入口，版本冲突、跨客户访问和重复请求冲突显式拒绝 |
| Preflight.check | 候选／已采纳计划、可信上下文、当前快照、检查阶段 → 检查记录和授权结果 | 复用 PlanValidator 与 PolicyPort；规划采纳和下发前检查分别留证，不自行写状态 |
| Executor.prepare / apply_event | 已获准执行单元、锁定记录及证据 → 变化集合／阻塞原因 | 不自行提交，不反调 TaskService；合法变化经 domain，TaskService 原子落库 |
| RobotPort.send | 已持久化 Command → send_observation | 只编码并写入现有连接，不擅自重试或改变计划 |
| RobotPort.events | V5 的接入设计将认证连接的机器人消息表示为 RobotEvent。当前分支仅将 cmd_status 转为这类指令回执事件，其他消息按第 2.3、3.2 节分发 | 错误来源、未知指令或类型不合法的消息不得作为指令执行依据；实际断开连接另按第 9 节处理 |
| Store.unit_of_work | TrustedContext → 客户范围内事务接口 | PostgreSQL 不可用时不下发指令，不切换内存“继续执行” |

RobotBinding 至少记录 customer_id、内部 robot_binding_id、允许的 wire_robot_id、命令／语音连接映射、凭据校验引用、服务端能力许可及 isolation_reason、isolation_evidence_refs。隔离时禁止该绑定的新指令，解封规则见第 7.3 节。语音连接 ID 与命令连接 ID 不能靠删除“cmd”后缀猜测为同一机器人，要有服务端绑定。

旧代码中的一个全局 token 不足以证明跨客户机器人归属。保留相同请求头，但凭据校验、客户成员与机器人归属以数据库中的当前业务记录为目标来源，具体发放方式见 B2。member_id 等字段不能绕过身份来源。缺必要政策则 unavailable，不默认信任所有设备。V5 的数据边界修订记录注明，当时登录／管理接口尚未实现，不能把预置 Bearer 凭据称为账号登录。

首版接入层用 FastAPI/Pydantic 校验外部请求；domain 使用独立数据对象和检查函数。Pydantic 是数据校验库，不是 Agent 框架，也不证明动作安全。

TaskService.recover 是第 9 节启动收尾的唯一用例，与停用入口共用 _abandon_task。正常反馈与旧指令历史反馈共用 domain 归约和同一事务接口，不另建恢复状态写入路径。PlannerPort 的实现置于 adapters/llm.py，负责供应商响应解析和超时；domain 不解析供应商响应。V5 曾提议对供应商连接做有限重试。当前任务的规划流程还有单独的内容纠正：模型输出被判为 ModelOutputError（可纠正的输出错误）时，只有本轮任务、分配等条件仍有效才再请求一次。第二次仍有这类错误，在任务仍有效且能保存该结果时记为 FAILED / PLANNER_REPAIR_FAILED。服务连接失败走依赖错误处理；纠正模型输出不重启已停止的任务，也不重发机器人指令。InputService 不成为第二个计划协调器。

Preflight 涉及外部政策查询时，网络查询在短事务之外完成；进入采纳或下发事务时核实返回证据对应的客户、计划、政策版本、新鲜度与当前生效引用。无法建立有效一致依据时阻塞，不能沿用过期结果。持久化与实际写入门的复查要求仍按第 8 节执行；不能为了统一入口把 ASR、LLM、政策网络等待或机器人发送放进长事务。

### 人工批准与执行前授权怎样组合

V5 将人工批准保存为独立的 ApprovalEvidence（批准证据），与客户、任务、计划版本和操作范围绑定。政策规定审批资格和有效期；未定义有效性时报告 unavailable。政策版本改变会使旧批准失效，继承批准须有另行明确的政策。人工拒绝或任务终结后，后续政策改变不会使任务复活。

PolicyPort.evaluate 先按当前身份、当前政策和操作范围得到 base_result，再计算 effective_result：

- base_result 为 deny 或 unavailable：直接拒绝或阻塞，历史批准不能覆盖。
- base_result 为 allow：无需人工批准，仍须通过其他执行检查。
- base_result 为 require_confirmation 时，V5 要求核实同客户、任务、计划版本、批准范围、撤销状态、有效期和政策版本，审批者仍具备相应资格且以上条件全部满足时，才得到 effective_result=allow 并记录 approval_refs。当前实现会在用户提交批准时检查审批资格；执行前的批准覆盖检查核对客户、计划编号和版本、范围、政策版本及撤销状态，时间窗口只在计划尚未开始时检查。批准在签发时刻生效，到期时刻已失效（签发时间 ≤ 检查时刻 < 到期时间）。
- **V5 的验收预期。** 计划要求人工批准时，如果尚未尝试下发、无在途结果未知，并且仅缺有效批准，排队任务应返回 WAITING_APPROVAL（等待批准）；重新批准并通过复查后回到 READY（可执行）并遵守排队顺序。已下发过动作且需再次批准时，原方案要求 BLOCKED / AUTHORIZATION_REQUIRED（授权受阻），获准后从保存位置重新检查，不能重做已完成步骤。

**当前分支的首次下发。** 对仍需人工批准、尚未尝试下发的计划，批准在哪一次检查时失效，会影响记录。以下过期情形均假定其余执行条件满足。

- 准备指令前检查时，仍需人工批准、计划尚未开始且没有批准记录的任务进入 WAITING_APPROVAL，原因是 AUTHORIZATION_REQUIRED。已有批准记录但因过期而没有有效批准的任务进入 BLOCKED，原因也是 AUTHORIZATION_REQUIRED。两种情形均不新建本次指令，也不发送。
- 第一次检查通过后，平台保存首条 PREPARED（已准备、尚未尝试下发）指令，再检查一次批准。若第二次核对有效期时批准已过期，任务进入 BLOCKED / AUTHORIZATION_REQUIRE_CONFIRMATION，保留已准备的指令记录。
- 前两项中因过期而受阻的任务都停止本轮推进，发送零条指令。当前代码依据该计划下所有指令的当前下发状态判断计划是否开始。只要至少一条指令的当前状态既非 PREPARED（已准备、尚未尝试下发），也非 NOT_SENT（已确认未发），即视为计划已开始。若某条指令曾进入 DISPATCHING、后来确认为 NOT_SENT，且该计划没有其他满足开始条件的指令，复查时仍按计划未开始处理，继续核对批准有效期。通过第二次有效期检查后，保存 DISPATCHING（已进入发送流程）的事务不再按提交时刻检查批准是否过期。首条指令记为 DISPATCHING 就算计划已开始。若批准在第二次检查后、实际写入网络前才过期，只要其余条件仍满足，首条指令仍可发送。之后的步骤同样检查当前政策、批准范围、撤销状态等执行条件，只免去已开始计划的批准时间检查。

任务因错误停止后，补记证据不会使它继续。用户拒绝、任务终结或计划版本改变也不会使旧批准重新生效。免审批只免人工批准，以计划保存时的机器人设置为准，不能越过政策拒绝、能力或就绪检查。[下发分支](src/robot_agent/application/task_service.py) · [批准覆盖检查](src/robot_agent/application/preflight.py) · [免审批规则](docs/robot-approval-bypass.md)

## 6 新增 HTTP API 与用户反馈

下表保留 V5 的 HTTP 接口提案，供识别原契约与兼容范围；它不修改 dlv/0，也不是当前已实现路由的完整清单。新路径统一用 /api/robot-agent 前缀，避免覆盖旧任务 API。V5 没有授权实施页面或迁移旧路由。网页受理与后台规划时机见第 1 节。

| API | 请求内容 | 成功结果与约束 |
| --- | --- | --- |
| POST /api/robot-agent/tasks | JSON text、可选已登记 robot_binding_id；Idempotency-Key 请求头 | 202 TaskView；完整计划尚未获准前不能产生机器人指令 |
| POST /api/robot-agent/tasks/audio | multipart audio；Idempotency-Key | 完成 ASR 后调用相同 submit，返回 202 TaskView；ASR 失败不创建可执行任务 |
| GET /api/robot-agent/tasks/{id} | 身份凭据 | 200 TaskView；包含 state、reason_code、计划摘要、当前步骤及结果可信度 |
| POST /api/robot-agent/tasks/{id}/clarifications/{cid}/answer | answer、expected_version；Idempotency-Key | 更新同一任务，记录回答后重新生成完整候选计划，不静默改原任务目标 |
| POST /api/robot-agent/tasks/{id}/decisions | plan_id、decision(approve/reject)、expected_version；Idempotency-Key | 只允许有审批权身份提交；计划版本已变化则拒绝旧批准 |
| GET /api/robot-agent/tasks/{id}/events?after={seq} | 身份凭据、游标 | 有界事件列表和 next_seq；授权策略下过滤敏感详情 |
| GET /api/robot-agent/resources/{kind} | kind 为 capabilities 或 environment | 返回客户范围内已生效版本及来源 |
| POST /api/robot-agent/resources/{kind}/versions | base_version、entries、source_refs | 校验及授权后保存新版本；不直接覆盖运行任务引用的旧版本 |
| POST /api/robot-agent/tasks/{id}/cancel | expected_version；Idempotency-Key | 仅在取消策略已配置且允许时受理；返回请求状态，不宣称已物理停止 |

V5 要求 TaskView 至少提供 task_id、version、state、reason_code、clarification、active_plan_id、current_step、result_summary、result_disputed。当前网页返回的 task_id（会话编号）用于找到对话，turn_id（本轮任务编号）用于区分其中的各轮任务，plan_id 标识本轮计划。验收关联见 T22。枚举见第 7 节。结果未知须显示为未知，不能显示为失败或完成。历史终态有争议时同时展示争议。

V5 提案要求 HTTP 错误统一返回 error.code、error.message、request_id，且不回传密钥或完整内部异常。401 为未认证，403 为已认证但无权限，404 隐藏其他客户对象，409 用于版本或幂等冲突，422 为输入格式不合法，503 为依赖或必要政策未配置。当前提交接口在缺少认证时返回 401，响应正文用 detail 说明原因。忙碌时新任务仍返回 202 并按队列处理，任务业务状态以任务查询为准。[任务提交接口](src/robot_agent/api/tasks.py)

### 幂等与澄清关联

幂等表示重发同一请求不会生成第二个任务。V5 用 customer_id、actor_id、操作路径和 Idempotency-Key 标识一次网页写请求。请求摘要、请求键和业务写入结果在同一事务提交。同一身份在同一操作重用同一个键却更改内容时返回 409。V5 规定同键同内容返回已有结果。当前首次提交重发时读取原请求关联的任务；会话内的文字消息重发时不会再建一轮，但返回该会话当前轮的视图。

V5 允许音频重试时再次识别，但同一请求只准受理一次。当前网页上传音频时，同键同内容且已有转写的请求复用已保存的文字。音频记录已关联任务时，先核对访问权限和指定的会话，再返回原关联轮次。即使会话已有后续轮次，这次重传也不会重新规划或执行。正在处理、已失败或同键改内容时不会用这次重发再启动识别。原始音频不默认持久保存，也不能因保留政策待定而写入生产日志。

dlv/0 语音消息没有已确认的跨连接请求幂等标识，不能要求机器人新增字段，也不能把两次相同文字永久合并。服务端可关联本连接内的语音轮次；跨重连是否重复提交无法仅靠文本保证，必须记录这个限制。

V5 原设计中，网页用 clarification_id 关联回答。机器人语音只有在可信身份、服务端绑定的会话及唯一待回答问题都能对应时才接入原任务。单凭 robot_id 不能合并不同用户的话；关联不明时只返回澄清提示，不触发执行。后续记载的交互由网页处理澄清与批准，当前普通文字追问的格式见第 4 节，回答旧等待澄清任务与开启新一轮的区别见第 7.1 节。

### 返回路径

V5 要求 TaskService 在所属状态事务中将追问、拒绝、计划状态和任务结果写成 TaskEvent。网页通过 TaskView 和 events 查询，机器人端将同一结果映射为 meta/done 等已有语音消息，不能向 dlv/0 连接直接发送内部 TaskEvent JSON。当前网页的 events 接口用会话编号定位查询时的最新任务轮次，只返回该轮序号大于 after 的事件。序号按轮次独立递增。要补查漏掉的通知，会话仍在原轮时沿用原序号；会话已换轮时，查询新轮从 after=0 开始。用同一会话编号和旧序号不能补回上一轮的事件。

V5 要求 result_summary（任务结果摘要）至少逐步列出机器人绑定、动作和参数摘要、指令编号、下发观察、接收或终态证据的引用、结果和未完成原因。文字结果从按客户和权限脱敏后的这份摘要生成。模型润色时不能添加动作事实。当前分支只为已有指令生成摘要。每条含 command_id（指令编号）、step_id（步骤编号）、robot_binding_id（机器人绑定编号）、action 和 args（下发动作及参数）、dispatch_state（下发状态）、outcome（动作结果）、evidence_ids（回执证据编号）、evidence_conflict（证据冲突标记）和 description（可读的动作描述）。计划步骤、任务原因及公开错误分别在 plan_steps、reason_code 和 error 中返回。[任务视图](src/robot_agent/application/task_service.py)

文字结果示例：“机器人 A 已确认到达桌边（s1/c1）。拿取水杯的指令（s2/c2）可能已发出，随后命令连接断开。本轮任务已结束，取杯结果未知；后续收到有效回执时会更新这条动作记录。”这些编号只用于说明。所有必要步骤均有合法成功证据时才显示“全部完成”。

Web 和机器人端的展示方式可以不同，事实来源和任务 ID 关联必须一致。机器人没有可用的用户反馈方式时，标为联调阻塞，不以“消息已发到 socket”宣称用户已得到结果。

<a id="states"></a>

## 7 状态转换

以下保留 V5 的任务与指令模型，表中注明后来发生变化的路径。这些是云端内部状态名，不要求机器人发送。V5 原设计要求所有状态变更都经过 domain/transitions.py（状态转换模块）和存储事务。当前分支由该模块归约指令反馈，调度、审批等任务状态由相应用例更新并持久保存。路由、客户端和模型均不能直接赋值。能否再推进任务，与能否补记已发指令的证据是两件事。

### 7.1 任务状态

| 当前状态 | 事件／条件 | 下一状态 |
| --- | --- | --- |
| RECEIVED／QUEUED | 无计划，有在线候选但均忙或被其他任务占用，或本任务尚未取得分配且有更早的合格任务竞争同一机器人 | QUEUED，继续等待分配，此时没有计划可以展示 |
| RECEIVED／QUEUED | V5 原表以 RECEIVED 状态下输入合法、必要资料可读取为规划条件。当前分支对尚无计划的任务按第 1 节选定唯一合格机器人并保存分配 | PLANNING，事务提交后调用模型；不能分配的其他原因见第 1 节 |
| RECEIVED／PLANNING | 缺少会改变结果的信息，需向用户追问 | V5 原状态 NEEDS_CLARIFICATION；当前模型用文字回复追问，本轮不下发动作 |
| NEEDS_CLARIFICATION（旧任务等待澄清） | 用户有操作权限并回答该问题 | V5 要求回答能关联原问题且版本匹配，满足后才回到 PLANNING 重新规划。当前会话文字入口把回答写回同一任务，保留任务编号，转回 RECEIVED 后重新调度。专用澄清接口还要核对问题编号和预期版本。若上一轮是普通文字回复 REPLIED，则用户的下一句话在同一会话开启新一轮 |
| PLANNING | 完整候选计划生成 | V5 原表先进入 VALIDATING（校验中）。当前分支在 PLANNING 中校验计划和授权，按结果直接保存任务状态；页面无需出现一个单独的 VALIDATING 状态 |
| VALIDATING（V5）／PLANNING（当前） | 检查通过且 effective_result=allow | READY |
| VALIDATING（V5）／PLANNING（当前） | 计划采纳时有效授权结果仍为 require_confirmation | WAITING_APPROVAL |
| WAITING_APPROVAL | 有权身份批准当前计划，重新检查仍通过 | READY |
| READY／QUEUED（V5 原设计还包括 BLOCKED） | 尚未尝试下发、无在途结果未知，本计划不免人工批准且仅缺有效批准 | V5 预期为 WAITING_APPROVAL。当前在准备指令前检查时，从未批准则进入 WAITING_APPROVAL，已有批准但过期则进入 BLOCKED / AUTHORIZATION_REQUIRED。 |
| RUNNING（当前分支已保存首条 PREPARED 指令，尚未尝试下发） | 首次检查通过，批准在第二次核对有效期时已过期，其余条件仍满足 | BLOCKED / AUTHORIZATION_REQUIRE_CONFIRMATION。保留该指令的已准备记录，停止推进，未向机器人发送。两次检查的区别见第 5 节。 |
| RUNNING（V5 原设计还包括 BLOCKED） | 已尝试下发，复查结果为 effective_result=require_confirmation | 保存已执行步骤和在途证据，阻止下一次下发。V5 原预期为 BLOCKED / AUTHORIZATION_REQUIRED 后在重新批准时复查；当前错误停止的轮次不会因之后的批准恢复。政策拒绝或不可用另按第 5 节处理。 |
| 已有计划的 READY／QUEUED | 需重新取得原目标机器人的分配，目标被占用或按顺序轮到更早任务 | QUEUED，保留原计划和目标。V5 原表还把尚未调度的获准计划列为 QUEUED；当前取得分配后回到 READY，下发前重新检查 |
| READY／QUEUED | 获准计划持有或重新取得目标机器人的分配，最新权限和执行前检查通过 | RUNNING |
| RUNNING | 正常收尾，未在处理暂停或取消 | V5 要求所有必要步骤确认成功后进入 SUCCEEDED。当前对剩余步骤的成功回报完成计步后，全部做完为 SUCCEEDED，有记录在案的跳过步骤则为 COMPLETED_WITH_SKIPS |
| 非终态 | 依赖不可用、权限需重新核实，或指令执行结果未知 | V5 要求进入 BLOCKED（受阻），保存具体原因和恢复位置。当前按实际原因分别保存任务状态和指令证据；业务错误已使本轮停止时，仍可补记可靠的指令证据 |
| BLOCKED | 条件后来恢复或收到迟到证据 | V5 原设计在没有未知在途动作时从保存位置复查，可执行但被占用则入队。当前对因错误已停止的轮次可以补指令记录，相反终态按第 7.3 节处理，不能自动重试或重新下发。用户之后发起的新轮次重新检查 |
| PLANNING／VALIDATING／WAITING_APPROVAL | 明确不支持、检查明确不通过、处理失败或用户拒绝批准 | V5 原方案记 FAILED（失败），附明确原因，不下发。当前实现对模型的 unsupported（无法完成）保存 REPLIED（已回复）；规划阶段遇到 PlanError（计划错误）保存 FAILED，模型输出的有限次纠正见第 5 节。规划时政策明确拒绝记 FAILED，依赖或政策不可用、前置检查受阻记 BLOCKED。用户拒绝批准则记 CANCELLED / APPROVAL_REJECTED |
| RUNNING | 匹配当前指令的明确 failed 终态 | V5 原设计在后续处理策略未获准时进入 BLOCKED / ACTION_FAILED，等待获准处理。当前正常执行中的任务收到该终态后进入 BLOCKED / ACTION_FAILED 并停止本轮推进，不自动重规划或重试。已请求取消、正在暂停或早已停止的情形按相应状态处理 |
| 非终态 | 取消策略允许且收到取消请求 | V5 经 CANCEL_REQUESTED 停止后续指令准备。当前受理取消时，有可能仍在执行的指令则记 CANCEL_REQUESTED 并等待证据；没有在途指令则直接记 CANCELLED |
| CANCEL_REQUESTED | 不存在可能仍执行的指令，且任务不再继续 | CANCELLED |

V5 的 FAILED、SUCCEEDED、CANCELLED 都表示任务终态。FAILED 须有明确的失败依据，单凭动作结果未知不能判失败。RESULT_UNKNOWN 描述指令证据，任务可以因故障阻塞，也可以已经因断线或重启而结束；后者仍须展示动作结果未知。TaskView 对外提供任务状态和结果证据。当前仓库还区分普通回复和用户主动暂停，二者不能视为业务错误。

V5 原设计用 resume_phase 表示从哪里核对：输入或规划回 PLANNING，获准但未开始的计划回 VALIDATING，在途动作回 RUNNING 仅用于核对反馈。未知结果未解决时不能执行下一步。调用者不能任意指定跳转位置。当前分支因错误停止本轮时会清空 resume_phase。同一任务再次按错误停止处理时，保留已保存的首个错误，不以新错误覆盖。错误记录通过 error.phase 保留出错阶段，供排查使用。用户主动暂停后可按该交互的条件继续执行。[错误处理](src/robot_agent/domain/errors.py)

取消请求不等于物理停止：在途动作可在当前机器人认证和发送资格仍有效时尝试发送既有 cancel，但无取消确认时继续等待可信证据。若收到符合第 7.4 节接纳规则的 succeeded，记录该动作已经完成，再结束剩余任务；不得向用户称动作已被成功中止。用户或成员停用按 R15 处理，机器人停用或有效命令连接断开按第 9 节处理；其他自动取消条件须另行确认，不沿用旧系统“重连即发 cancel”的做法。

### 7.2 指令状态与证据

Command.dispatch_state 为 PREPARED、DISPATCHING、SENT；当前实现还用 NOT_SENT 标记能证明没有发出的尝试；Command.outcome 为 NONE、RUNNING、SUCCEEDED、FAILED、RESULT_UNKNOWN。下发状态和动作结果分开记录，避免“本地发送失败”覆盖机器人已报告的成功。

| 输入或事件 | 云端处理 |
| --- | --- |
| 已保存指令但尚未进入 DISPATCHING | PREPARED；按事务记录可确认尚未尝试下发 |
| 下发前事务提交 | DISPATCHING，记录本次连接代次 |
| WS 写入返回成功 | 写 sent_at／SENT，但不覆盖已到达的执行反馈结果 |
| 匹配的 cmd_status.pending | 记录机器人已报告该指令；不推进步骤 |
| 匹配的 cmd_status.running | outcome=RUNNING，记录机器人接收证据；不推进步骤 |
| 匹配的 cmd_status.succeeded | 首次有效成功记录指令 SUCCEEDED。正常执行时只计入一次；正在取消或等待该指令收尾以暂停时，同样将该步计入已完成步骤，分别结束任务或转为 PAUSED，均不发下一步。早已停止推进的任务不新增已完成步骤；重复与相反终态见第 7.3 节 |
| 匹配且首次给出终态的 cmd_status.failed | 记录原指令 FAILED，该步不计为完成，也不自动重发。任务尚未停止推进时，若正在取消则转为 CANCELLED（已取消），若正在等待该指令收尾以暂停则转为 PAUSED（已暂停）。两种情况都不发下一步。正常执行时按第 7.1 节的动作失败规则处理。已停止推进的任务只补原指令证据，保留任务状态和结束原因。相反终态另见第 7.3 节 |
| DISPATCHING／SENT 后断线、超时或写入结果不确定 | 若既无终态、也不能证明未发，记 RESULT_UNKNOWN；保留原指令，第 9 节决定任务与分配的处理 |
| 同一终态重复到达 | 幂等处理，不重复推进 |
| 同一指令出现互相冲突的终态 | 保存并报告冲突证据，按第 7.3 节判定隔离范围及已结束任务的例外，不覆盖或撤回已执行动作 |
| 未知 cmd_id、客户或机器人不匹配、来自失效连接的反馈 | 不用该反馈改变任务或指令。V5 要求保存受限诊断。当前分支在任务服务中查不到绑定就返回，找到绑定但找不到指令则记诊断。旧连接反馈的处理位置见第 7.4 节。 |

pending/running/终态回执可作为机器人报告已处理该指令的证据。V5 用 receipt_observed_at 表示观察到接收的时间，无反馈时取 null。当前指令表没有这个字段，通过指令关联的回执记录及其接收时间查证。具体哪些回执留存见第 7.3 节。终态可以先到，机器人不必补发中间状态；不得虚构接收时间或独立的 accepted 确认。[数据边界清单](docs/data-configuration-boundaries.md#23-当前所有数据库表及字段核对索引)

detail 和 error_code 按现有协议保存为诊断信息，不从自然语言猜测已完成或自动重试条件。反馈含大体积产物时走明确的大小与类型检查，不把任意 base64 写入业务日志。

### 7.3 指令结果的更新优先级

处理机器人反馈时，先按第 7.4 节核对来源和指令归属。下表列出反馈、发送异常等事件对已有结果的影响，优先于第 7.2 节的逐事件说明。处理事件时先锁定对应 Command，按当前状态判断，不能按消息到达顺序直接覆盖 outcome。 当前分支核对来源并找到原指令后，按客户和事件编号查重。若已保存的回执与本次的指令编号、机器人绑定、来源连接代次和状态均相同，则直接忽略。即使原回执是 pending 或 running，也不新增回执记录或任务事件，不改变执行进度。若复用同一编号但上述任一字段不同，PostgreSQL 存储适配器会报 ConflictError（事件编号冲突）。

| 当前 outcome | 新事件 | 允许的变化 |
| --- | --- | --- |
| NONE | 合法 running／succeeded／failed | 分别转 RUNNING／SUCCEEDED／FAILED；pending 仅补接收观察 |
| RUNNING | pending 或重复 running | 保持 RUNNING，不推进步骤。V5 要求两种回执都补记观察。当前收到迟到的 pending 不新增回执记录；再次收到 running 且是新的事件编号，会追加回执证据。 |
| NONE／RUNNING，且 dispatch_state 为 DISPATCHING／SENT | 下发不确定、超时、断线 | RESULT_UNKNOWN |
| NONE，且 dispatch_state 为 PREPARED | 断线或等待连接超时 | 保留 PREPARED / NONE，表示尚未尝试下发。V5 原设计允许先阻塞，条件恢复并重新检查通过后才首次下发。当前任务如果已因错误停止或按第 9 节结束，旧指令不再下发 |
| RESULT_UNKNOWN | pending 或 running | 保持 RESULT_UNKNOWN，可继续跟踪；不解除后续动作阻塞。当前分支不会为这两种中间状态新增回执记录 |
| RESULT_UNKNOWN | 通过第 7.4 节核验的 succeeded／failed | 转对应终态，按终态事务处理 |
| SUCCEEDED／FAILED | pending、running、发送异常、超时或断线 | V5 要求保留终态，只追加观察，不再推进。当前分支对终态后迟到的 pending、running 直接返回，即使是新的事件编号也不新增回执记录或任务事件。发送结果回调另按下文处理。 |
| SUCCEEDED／FAILED | 同一终态 | 保持原终态，幂等返回 |
| SUCCEEDED／FAILED | 相反终态 | 保留两份证据，evidence_conflict=true；按下文处理争议、隔离与历史任务例外，不覆盖原指令终态 |

处理成功终态时还必须检查 Task 状态：CANCEL_REQUESTED 不进入下一动作；已有权限或证据冲突阻塞不因一个成功反馈自动清除。已经执行的动作不能因后来的冲突被“撤销记录”。已有 SUCCEEDED 或 FAILED 时，下发回调只补下发状态、时间或传输观察，保留已确认的动作结果。尚无终态时，能证明未发则记 NOT_SENT / NONE，写入可能已开始且结果不明则记 RESULT_UNKNOWN。

收到相反终态时，保存冲突证据，标记 Task.result_disputed，保留原指令终态，并追加可见事件。按原任务结束原因分别处理：

- **因命令连接断开、机器人停用或平台重启结束。** 只补旧指令的历史与争议记录，保留原任务终态和结束原因。该迟到回执不隔离机器人，也不妨碍下一任务。
- **其余适用隔离的冲突。** 在同一事务保存证据引用，将机器人绑定的 isolation_reason（隔离原因）设为 EVIDENCE_CONFLICT。原任务保留已正常结束的终态，早已停止推进的原任务保留原状态和停止原因。当前仍可推进的原任务进入 BLOCKED / EVIDENCE_CONFLICT。已使用该绑定的其他未终结任务也进入 BLOCKED / EVIDENCE_CONFLICT，设置 result_disputed 并追加可见事件，阻止其后续下发。已发动作仍按第 7.4 节核对反馈。

同一机器人绑定上，设置隔离与检查隔离后将指令标为 DISPATCHING（准备写入连接）必须串行化，即两者不能同时依据隔离前的状态完成。如果隔离先完成，指令不得再转入 DISPATCHING。如果指令先转入 DISPATCHING，实际写入前仍须复查隔离。隔离前已经开始的网络写入仍可能到达机器人。

隔离持久保存，重启、重连及无关成功反馈均不能自动解除。解封须有核实冲突的证据及获准处理策略（B5）；未定义该策略则保持隔离，不新增默认自动解封行为。

### 7.4 重连后的执行反馈接纳规则

dispatch_generation 是指令最初下发时的连接代次；RobotEvent.connection_generation 是本次反馈来源连接的代次，两者不能要求永远相等。

V5 要求在接纳反馈前核对当前有效认证连接、客户（customer_id）、机器人绑定（robot_binding_id）、获准的机器人标识（wire_robot_id）、原指令编号（cmd_id）及其计划和执行单元。原指令必须在该绑定下有持久记录，当前下发状态为 DISPATCHING 或 SENT。仍是 PREPARED，或曾进入 DISPATCHING 但后来确认 NOT_SENT 的指令，即使编号匹配也不能凭回执推进。

R16 要求接收反馈时核对数据库中的机器人凭据有效性，不能只认连接建立时的认证结果。凭据失效后拒收该凭据及其已有连接的反馈；默认未完成原因与未知结果的处理以[数据边界清单第 4.1 节](docs/data-configuration-boundaries.md#41-读写责任与生效契约)为准。按此要求，失效后的载荷不能用作执行证据、覆盖历史结果或凭自报 ID 修改其他任务。当前分支在连接建立时用部署配置认证，处理反馈时会查绑定及其连接代次。这两项检查本身不能证明已实现数据库凭据撤销后的逐次拒收。

新连接可以按上述条件补报旧连接下发的指令。例如 G1 下发后断线，重新认证的 G2 上报同一 cmd_id 的合法终态时，按第 7.3 节将证据归回原指令。因断线结束的任务保持原结束原因，迟到的终态或争议均不触发下一步。来自失效 G1 的反馈不能改变进度。当前分支在连接入口直接丢弃被替换连接发来的帧。若事件已进入任务服务，此时才发现连接代次过旧，则写入受限诊断并返回。真机是否会在 G2 补报仍待 B1 核实。

连接登记更新和反馈应用应串行检查当前代次；迟到反馈关联旧计划的原始指令，不得被当成新计划当前步骤的结果。

## 8 PostgreSQL 记录及事务边界

采用新表前缀 ra_，避免在未迁移评审时改写旧任务表。下表保留 V4 所需逻辑记录，不能仅为减少表数删除恢复或授权依据；数据对象不必各自建表。迁移脚本必须落实对应唯一键、外键和检查约束，不依赖客户端自觉传对 customer_id。

| 表 | 核心字段及约束 |
| --- | --- |
| ra_robot_bindings | customer_id、binding_id、允许的 wire_robot_id／语音映射、凭据校验引用、allowed_capabilities、enabled、isolation_reason、isolation_evidence_refs；认证凭据不以明文返回或落日志 |
| ra_resource_versions | customer_id、kind、resource_id、revision、payload、source_refs、created_by、created_at；版本不可覆盖，记录生效版本指针 |
| ra_resource_heads、ra_inputs | 当前分别保存资料生效指针、音频处理幂等／转写／任务关联；实际字段见数据边界清单，不默认保存原始录音 |
| ra_tasks | customer_id、task_id、actor、goal_text、state、reason_code、resume_phase、active_plan_id、clarification、queue_seq、queued_at、result_disputed、version、timestamps |
| ra_plans | customer_id、plan_id、task_id、revision、完整 steps、snapshot_refs、validation_id；(customer_id, task_id, revision) 唯一 |
| ra_units | customer_id、unit_id、task_id、plan_id、binding_id、state、next_step_id、version |
| ra_commands | customer_id、command_id、unit_id、step_id、attempt、不可变 wire 内容、下发与结果字段；(customer_id, unit_id, plan_id, step_id, attempt) 唯一；command_id 唯一 |
| ra_decisions | customer_id、decision_id、task_id、plan_id、step_id、kind(validation/authorization/approval)、result、rule_or_policy_version、evidence_refs、created_at；approval 类型还需保存 ApprovalEvidence 字段 |
| ra_robot_events | customer_id、event_id、binding_id、connection_generation、cmd_id、received_at、受限 payload；重复消息不能导致重复状态推进 |
| ra_task_events | customer_id、task_id、seq、task_version、event_type、public_payload；(customer_id, task_id, seq) 唯一 |
| ra_request_keys | customer_id、actor_id、operation、key、request_digest、result_ref；前四项唯一 |
| ra_execution_guard | 原字段 deployment_id、customer_id、task_id、unit_id、binding_id、owner_run_id 和 state 保留。0008 加入 allocation_snapshot（分配快照），支持规划前分配；0009 加入 allocation_id（分配编号），以 (customer_id, binding_id) 唯一标识每台机器人的占用，同客户的 task_id 也唯一，allocation_id 单独唯一。原部署级单活动名额被每台独立分配取代。 |
| ra_runtime_owner | deployment_id 主键、owner_host_id、owner_run_id、state、started_at；只保存部署运行所有权，不承载客户业务数据 |

上表是逻辑职责，不是全部已实现 DDL；2026-10-14 核对的 15 张表及当时字段见[完整数据库索引](docs/data-configuration-boundaries.md#23-当前所有数据库表及字段核对索引)。该次核对列出的待建模型包括客户、账号、成员、凭据校验／撤销、客户政策版本和必要管理审计，不因记录中包含 customer_id/actor_id 就已经有完整管理模型。

父子记录使用带 customer_id 的复合关联约束；更新语句必须包含 customer_id 和预期 version。跨客户关联在存储层再次拒绝。错误中的对象存在性不能泄露给其他客户。

执行快照既引用资料版本，也保存当时的机器人技能与就绪观察，避免只保存指向可变内存字典的引用。所有状态与决策记录的时间语义为 UTC；任务事件序号在任务事务中递增。

### 必须原子提交的四组变更

1. **受理任务**：请求幂等键、Task 及首个 TaskEvent 一起提交。
2. **采纳计划**：不可变 Plan、ValidationRecord、AuthorizationDecision、执行安排和 Task 状态一起提交。人工批准绑定具体计划版本，不批准一个可随意替换的 task_id。
3. **准备下发**：锁定执行单元及执行占用，复查当前计划、权限和执行条件，保存检查依据及 Command，提交后才允许 WS 写入。
4. **处理终态**：保存 RobotEvent、检查指令归属及当前版本、更新 Command、按任务是否仍可推进处理 ExecutionUnit、汇总 Task、追加 TaskEvent，一起提交。重复终态命中已处理状态时不再次推进。

数据库事务不能覆盖物理动作。不能在事务重试时重跑 WS 写入，也不能把模型、ASR 或 WS 网络等待放在长事务中。

### 下发伪代码

```text
advance(unit):
  在事务中核实客户、计划版本、唯一执行权、机器人占用和授权
  若当前步骤已有活动指令或结果未知：返回当前状态，不创建第二条
  保存 PREPARED 指令及执行前检查结果
  再以条件更新标记 DISPATCHING，绑定当前连接代次
  提交后调用 RobotPort.send，最多一次
  收到发送结果后，重新读取指令。写入成功则补记 SENT，保留已有动作结果
  写入未成功时，已有 SUCCEEDED／FAILED 则保留终态及已有下发状态，只记发送观察。尚无终态时，能证明未写出才记 NOT_SENT / NONE，否则记 RESULT_UNKNOWN，等待核对
```

V5 要求在准备指令和标记 DISPATCHING 之间发生等待时，标记时重新核实授权、资料有效性和执行权，禁止沿用已过期的检查结果。当前分支检查批准有效期的实际时点及可能发送的情况见第 5 节。若在这两次写入之间或之后重启，按第 9 节用持久记录区分 PREPARED 与 DISPATCHING／SENT。仅凭缺少 sent_at 无法判断指令是否已发送。

生产依赖真实存储和模型。检查、授权或持久记录缺失时禁止下发。测试数据、旧内存实现与真实平台的使用边界见文首“真实测试与证据”。

### PostgreSQL 任务队列

队列保存在 ra_tasks 中。网页提交仍返回 202 TaskView（已受理的任务视图）。机器人忙时接受任务排队，随后自动调度，不返回 TASK_BUSY。选机条件及何时调用模型见第 1 节。

队列以 queue_seq（提交序号）确定同一台机器人的合格任务顺序。QUEUED 有两种含义：无计划的任务正在等分配，已有计划的任务正在等原目标机器人。后者取得分配后仍须通过执行前检查。仅凭排队状态不能认定已经生成或批准计划。

排队任务不自动过期，通常保留到执行或用户取消。用户或成员停用按 R15 取消受影响的队列任务；机器人停用及平台重启见第 9 节。待澄清、待批准和依赖不可用的任务不能下发。

单实例调度循环在启动、任务终结和有界周期扫描时检查数据库。进程内唤醒只负责减少等待，数据库记录才是队列依据。已有合格目标但因占用而等待时保留 QUEUED，不丢任务，不夺取其他任务的占用；各台机器人可分别执行。

任务开始前重查发起方权限、计划版本、能力、就绪时效及隔离状态。批准失效按第 5 节和第 7.1 节分流；V5 要求其他执行条件变化导致无法下发时进入 BLOCKED 并记录原因。已停止轮次按第 7.1 节处理。不静默换目标、换机器人或使用无效批准。仍在跟踪的未知在途动作影响相应机器人；连接断开、停用或重启结束任务时按第 9 节处理其分配。取消尚未开始的排队任务时，平台不向机器人发送 cancel（取消动作指令）。

启动后只调度新任务。旧队列和旧指令按第 9 节的重启流程处理。

### 首版唯一执行权的实现方案

ra_runtime_owner 约束哪个进程可以下发；ra_execution_guard 记录各客户、机器人和任务的独立占用。实例所有权、任务分配和机器人动作证据分别处理。释放分配后仍保存原指令的结果或未知事实。

双锁和两种记录不是多机器人调度或自动接管平台：主机锁控制同主机进程重叠，数据库锁控制部署执行权，持久任务占用防止未知在途动作被当成空闲。V5 保留 V4 的这一安全提案，封装在 Runtime／RobotPort 写入门，不把锁检查散布为多套业务状态机。只有用部署与故障场景证明等效保障后才能替换；“首期单实例”是必须执行的约束，不能代替保证单实例的机制。

本稿提出以下单主机运行机制作为第 11 节部署方案的一部分，仍需结合 B6 确认部署环境：

1. 每个 deployment_id 固定一个获准主机。进程先取得本地主机持久目录中的排他进程锁，全生命周期持有，不删除或替换锁文件。macOS/Linux 可用 Python 标准库 fcntl.flock；其他平台必须提供并验证等效实现后才能启用执行。
2. 使用独立、不可自动重连回池的 PostgreSQL 连接，取得 deployment_id 对应的会话级 advisory lock。锁键用固定配置的整数，不用随进程变化的 hash()。未取得任一锁的第二进程不得注册为下发者。
3. 在事务中检查 ra_runtime_owner。相同获准主机在取得两把锁后，可以创建新的 owner_run_id 并进入恢复；不同主机不能因数据库锁已释放就自动接管，必须先确认原主机已停止且不会继续发送，再通过受控部署变更启用。
4. 每次准备指令及每次实际 WS 写入前，检查本地禁止发送标志、持锁连接健康和数据库 owner_run_id。V5 的要求是持锁连接丢失、所有权不符或存储故障后，本进程永久禁止发送，须重启、重新取得两把锁，再按第 9 节收尾。当前分支有差异：运行循环发现执行权失效或存储连接中断时停止本轮调度，有限次探测数据库。探测成功且原执行权已失效时，同一进程可以在原获准主机重新取得两把锁，成功后继续调度；探测耗尽或未能重新取得执行权时退出调度循环。这个分支不执行平台重启收尾。[运行循环与执行权](src/robot_agent/runtime.py)
5. 正常关闭先禁止新下发，收尾当前 WS 写入并记录能确定的结果，关闭命令连接，再释放数据库锁和本地主机进程锁。异常退出造成的在途结果按第 9 节处理。

数据库会话锁在连接结束时释放，因此它单独不能防止仍持有机器人连接的旧进程继续发送。本地主机进程锁和禁止跨主机自动接管用于弥补这个边界；这是首版固定主机、单实例约束下的方案，不是跨机器的热备保障。锁丢失前后已发出的指令仍可能在机器人执行，不能以新进程获得锁为由重发。

不允许绕过 RobotPort 写入门直接操作 WS；不得通过改 deployment_id、owner_host_id 或另建锁文件绕过互斥。发布工具必须验证固定主机及唯一运行进程。参考 [PostgreSQL 会话级锁语义](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS) 与 [flock 语义](https://man7.org/linux/man-pages/man2/flock.2.html)。

<a id="recovery"></a>

## 9 普通断线、机器人停用与平台重启

下面分别说明有效连接断开或被替换、机器人停用、平台重启影响哪些任务，并列出同一连接重复上报时的处理。

| 场景 | 当前处理 |
|---|---|
| 仍启用机器人的有效命令连接断开，或被新命令连接替换 | 当前绑定的相关未结束任务记为 CANCELLED（已取消），结束原因为 COMMAND_CONNECTION_LOST（命令连接断开），释放该任务的分配。新连接注册时即处理旧任务，失效旧连接随后清理不影响新连接。合法迟到回执只补因断线或替换而结束的旧任务的指令证据。 |
| 同一有效命令连接重复上报 hello，身份匹配且机器人仍启用 | 保留连接代次，更新观察并核对忙闲。若上报的非空 busy_cmd_id（正在执行的指令编号）匹配不上该机器人的在途指令，或上报忙碌而该机器人没有在途指令，则隔离绑定，把关联的未结束任务记为 BLOCKED / UNTRACKED_EXECUTION（因发现未登记的执行而阻塞）。正常上报不触发这项隔离。 |
| 机器人停用 | 按已有分配或计划明确关联该机器人的全部未完成任务记为 CANCELLED（已取消），结束原因为 ROBOT_DISABLED（机器人停用），释放仍持有的分配。已有计划指向本机的任务，即使已释放占用也在结束范围内。其他机器人的任务及尚无目标机器人的任务照常处理。停用时不额外发物理停止指令。重新启用不恢复旧任务。 |
| 平台重启 | 全部旧未完成任务按下述顺序处理。 |

普通回执超时、写入结果不确定与命令连接断开是不同事件。没有终态时按第 7.3 节区分可证明未发与可能已发。仅回执超时或写入结果不明时，可能已发的指令保留未知结果，任务仍有在途指令时保留相应占用；第 9 节所列的任务结束事件另行处理。busy=false、重连或位置变化不足以证明成功。V5/C1 曾设计普通断线后保留占用、待补报再续做；当前分支已在提交 0d4c0c5 中更改命令连接断开处理。依据见[任务服务](src/robot_agent/application/task_service.py)及[不重试验收记录](tests/manual/real_no_retry_acceptance.md)。

平台重启采用不同的已确认规则：

1. 正式启动在接受新请求之前，把所有未结束旧任务标为 CANCELLED / RESTART_TASK_LOST，包括待澄清、待批准、暂停和未分配任务。
2. 同一事务保留任务、计划、指令和事件历史，释放旧任务的精确分配；已经结束的任务不改。清理失败整体回滚并拒绝启动。
3. PREPARED 指令不发送；可能已发送但没有可靠终态的指令保留 RESULT_UNKNOWN。重启后不续做、不重新规划旧任务。
4. 旧指令的合法迟到回执仅更新历史结果／冲突证据，不复活旧任务、不覆盖重启结束原因、不发下一步、不影响新任务的占用。旧连接或错误机器人仍拒绝。
5. V5 重启流程要求机器人重连并上报当前忙闲、就绪和资料后，新任务才竞争分配。当前分支按第 1 节用重连后的资料、占用和有效忙闲证据选机，忙或未知不能当作空闲；选到机器人后，采纳候选计划时检查分配快照中的动作就绪字段。实际下发前再读当前快照复查。重发旧请求不会重开已结束的任务。首次提交、会话内文字消息和已关联任务的网页音频，各自按第 6 节的重发规则返回，验收见 T05。要重新执行须发起新任务。
6. 不额外发送物理停止指令。任务已结束与机器人已停下分别报告，已有可靠结果保持原事实。正常排队、用户主动重试或取消、单台连接断开分别按各自规则处理。

没有真机完整历史补报保证；模拟测试只验证平台如何处理收到的证据。机器人端协议和物理动作验收仍另行授权。

## 10 能力和环境资料维护

维护流程为：已认证维护者 → resources 入口 → 权限检查 → 格式及来源检查 → 保存新版本 → 更新生效指针 → 新任务使用新快照。

按第 4 节的资料归属维护版本及来源。客户归属、机器人绑定由对应业务记录核实；业务名称不能直接当作新增的机器人协议技能。

运行计划固定引用原版本；下发前同时检查当前授权和实际可用条件。更新后发生冲突时阻塞并重新核实，不静默替换正在执行的指令参数。资料缺失与大模型不理解任务是不同原因，错误码应区分。

具体维护人员、修改审批以及生效政策仍需确认。未获准的资料写入返回拒绝；禁止用默认演示桌子、杯子、技能目录充当生产资料。

## 11 配置与运行

首版部署采用 R10 的基线，业务队列的保存与调度见第 8 节。客户共享或专属部署、存储物理隔离形式未定；访问隔离不因此推迟。

V5 将存储连接、运行所有权、平台供应商连接与秘密、技术限额归入部署配置。普通账号、客户成员、机器人登记、业务许可和客户政策的目标维护位置为数据库。系统持久记录、临时连接与程序规则不强行归成配置。字段级完整清单、更新者、重启／在线生效规则、迁移及默认值与实现的差异，统一在[数据边界文档](docs/data-configuration-boundaries.md)维护。

2026-10-14 核对时 build_app 从 JSON users/robots/policy 构造启动内存身份／政策并初始化绑定；当前分支的部署入口仍从这些配置构造身份和政策，并在数据库初始化机器人绑定。数据库中已有绑定记录，不能据此判定账号和政策的动态管理已实现。[部署说明](docs/deployment.md)保留当前格式并标明临时用途。账号创建、登录协议、外传／保留和政策维护细节在相关实现／启用前确认；本节不授权运行迁移或操作生产。

敏感值不写示例、不返回客户端、不进入模型或日志。部署须记录实际参数。技术限额、响应目标等所有部署参数的默认值均不能当作批准值。V5 数据清单记载 GPT、DeepSeek 的模型请求默认 30 秒及语音识别封装层的额外限制。当前[模型连接配置](src/robot_agent/config.py)对 GPT、DeepSeek 的缺省值仍为 30 秒，relay 为 240 秒，各自可通过配置覆盖。依赖故障只影响相关能力，语音识别故障不能切断机器人反馈。

V5 早期启动方案依次检查配置、装配存储与身份绑定、加载动作契约、隔离未结束任务，然后开放认证连接与任务受理。开放后先核对并恢复有证据的旧任务，再允许在执行槽空闲时调度新任务。未知的旧在途结果允许新任务入队，但阻止新指令下发。该方案已被第 9 节的重启决定取代。当前启动时检查配置、装配存储、身份绑定和动作契约。启用下发时须先取得执行权。无论下发开关是否开启，均须完成第 9 节的旧任务收尾，才开放认证连接与任务受理，按每台机器人的当前状态调度新任务。正常关闭按第 8 节“首版唯一执行权的实现方案”第 5 项所列的 V5 顺序处理。关闭连接不能证明机器人停机。

延迟分别记录：输入处理耗时、规划耗时、首指令下发耗时、步骤间衔接耗时。尚无用户批准的硬时限，不写未经测量的性能承诺。

<a id="acceptance"></a>

## 12 开发顺序和验收测试

P0–P5 是 V5 的实施顺序。每阶段限于获准范围，先穿通一条最短任务链，再逐步补齐存储、协议、异常和真机证据。原 P0 曾提议在隔离测试中用明示的 Planner、Robot、Store 替身贯通早期流程，不将其用作生产降级或交付证据；11 月 5 日确认的测试规则取代这一做法。首期完成必须满足全部 T01–T26 及其适用前置条件。另须逐项核对 A01–A07 的实际证据和未验证范围。

| 阶段 | 实现范围 | 进入下一阶段的条件 |
| --- | --- | --- |
| P0 | 在隔离的真实平台、真实存储和业务链路上贯通受理、候选、检查、计划采纳、指令、回执与用户结果；模型调用走真实实现 | 检查职责和拒绝时零下发。构造协议输入须标识；平台检查与真机动作验收分别取证 |
| P1 | 扩展 domain 状态、TaskService／Executor 共同反馈归约与资料边界；PostgreSQL 事务、幂等、客户隔离 | T01—T07 中实际相关场景通过；T01 用已识别文字验证入口，实际 ASR 在 P4 补验 |
| P2 | dlv/0 编解码、认证绑定、连接代次、真实 Store 与协议模拟器联动 | T08—T12 通过；协议模拟不连接真机，不要求新增机器人字段 |
| P3 | 持久队列、唯一执行权、崩溃窗口、恢复及批准再检查 | T13—T18、T23 后端队列场景通过；内存测试不足以证明双进程／数据库断连保障 |
| P4 | 真实模型及外部 ASR、HTTP API、资料维护、文字／语音共享入口、最小客户端和兼容输出 | 补齐 T01、T19—T23；演练一条提交到结果的客户端组合链路；相关 B2—B7 落实 |
| P5 | 受控真机联调与部署核验 | B1—B7 中首版相关资料／政策落实并获准联调；T24—T26 通过，按本节首段逐项核对首期完成条件及证据 |

建议在 tests/robot_agent 中为以下场景建立可自动执行的测试。PostgreSQL 集成测试使用隔离测试库；真机联调需明确授权对象，不能把生产凭据用于随意测试。

| 测试 | 场景与预期 |
| --- | --- |
| T01 | 文字与 ASR 文字进入同一任务业务入口 |
| T02 | 完整计划尚未生成、检查失败或未获准时，RobotPort.send 调用次数为 0 |
| T03 | 未知动作、遗留 grasp 新计划、虚构 skill_id／路点、循环依赖被拒绝；能力快照缺失为 BLOCKED 而非默认支持 |
| T04 | 客户、用户、动作、指令及执行单元概念分离；非法状态变化不能直接写入 |
| T05 | 用同一身份在同一操作中重发同键同内容的请求。重发创建任务的首次文字请求，返回原任务。会话已有后续轮次时，重发旧文字消息返回当前轮，重传已关联任务的网页音频返回原关联轮。三种情况均核对 task_id（会话编号）相同，重发前后的轮数、用户消息数和受理记录数均未增加。同键改内容返回 409。 |
| T06 | 候选计划、检查或授权记录保存失败时不下发；外键禁止跨客户关联 |
| T07 | 其他执行条件均满足，对同一可执行步骤同时发起两次推进或出队：恰好产生一条有效指令。每台机器人同一时刻只有一个任务占用；其他机器人可独立执行各自的任务。 |
| T08 | 现有路径、robot_id、x-robot-token、ready、hello、command 和 cmd_status 格式不变 |
| T09 | 身份不匹配的 hello 不得注册冒用身份或用该帧更新观察。首次登记与已登记连接上的不匹配分别按第 2.1 节核对。其他客户的 cmd_id、未知指令、失效连接的回执均不得凭该回执改变业务状态或结果。指令仍是 PREPARED 或已确认 NOT_SENT 时，即使编号匹配也不能据此推进。按第 7.4 节分别验入口丢弃旧连接的帧，以及任务服务发现代次过旧后保存诊断。 |
| T10 | pending/running 不计为完成。首次有效 succeeded 在正常任务中只计一步；取消中或等待指令收尾以暂停时，首次有效 succeeded 按第 7.2 节计入已完成步骤并收尾，不发下一步；已经停止推进时不再计步。failed 不自动重试；跳过中间状态也要能处理可靠终态。重复与冲突见 T11 |
| T11 | succeeded 后迟到 running、发送异常、超时或断线均不回退结果。对迟到的中间状态按第 7.3 节分别核对指令结果和数据库内的回执记录。另验成功或失败回执早于发送返回时，已有终态保留，发送报错也不能将该指令改记未发送。重复终态不重复推进。正常结束的任务收到迟到冲突时保留原终态并记录争议，按第 7.3 节核对隔离先完成、指令先标为准备下发以及写入已经开始三种先后关系。另测第 9 节因断线、停用、重启而结束的任务，旧回执只补历史、不影响新分配。 |
| T12 | cancel 发送成功不宣称停止；interrupt 和语音 stop 不被当作物理急停；不发送 dlv/1 或自定义查询 |
| T13 | 在 PREPARED、DISPATCHING、SENT、反馈落库前后分别中断，恢复行为符合第 8、9 节；PREPARED 后断线仍保留未尝试下发事实，不产生未知在途动作。另核对曾进入 DISPATCHING、随后证实未发并记为 NOT_SENT 时，迟到回执按 T09 拒绝 |
| T14 | busy_cmd_id、busy=false 或位置不能证明动作完成；区分回执超时、有效命令连接断开和实例重启（第 9 节）。检查各自的分配变化及未知指令记录；持续遥测或重建快照均不能延长旧就绪证据，重连须取得新连接的就绪证据 |
| T15 | 新的当前连接 G2 可按第 7.4 节补报同一指令；失效连接 G1 不能推进。迟到回执不能推进已结束的任务。相反终态是否隔离绑定，按 T11 区分结束原因；连接中断时，可能已发且仍无可靠终态的指令保留 RESULT_UNKNOWN。尚未尝试下发、已证实未发及已有终态的指令按第 7.2–7.3 节保留各自事实 |
| T16 | V5 要求人工批准在每次下发前覆盖当前计划，有效期内不重复索要。按 V5 预期，批准撤销或过期、政策版本变化、当前政策拒绝或不可用、能力冲突时均禁止下发。V5 还要求核对排队时失去批准、重新批准后复查入队、已下发后再次需要批准时不重做已完成步骤。对照第 5 节的当前分支行为，分别核对首条指令准备前检查时已过期、保存 PREPARED 后第二次核对有效期时已过期、第二次有效期检查通过后至实际写入网络前才过期（分别在保存 DISPATCHING 前后取证），以及后续步骤开始前才过期。对各场景核对任务状态、原因、指令记录及实际发送数，分别记录 V5 预期与分支结果。免人工批准仍须核对政策和能力。 |
| T17 | 计划版本变更后旧批准不可用，旧反馈只能关联原指令 |
| T18 | 按第 9 节验新连接替换旧连接并结束旧任务，旧连接清理不删除新连接。另验同一有效连接重复上报身份匹配的 hello，连接代次保持。正常上报不隔离。上报陌生的在执行指令，或上报忙碌但平台未登记任何该机器人的在途指令，应隔离绑定并阻塞关联的未结束任务。第二进程拿不到进程锁或数据库锁时不能下发；失去执行权期间禁止下发。V5 还要求原进程此后永久禁发。按第 8 节核对当前分支重获两把锁和未能恢复的路径，记录与 V5 的差异；新主机不能自动接管；重启结束旧任务并释放其占用，未知指令事实保留 |
| T19 | ASR、大模型、政策或存储未配置时显式拒绝相关操作，不虚构成功 |
| T20 | audio／segment 输入、meta／done 及 idle/error 收尾与旧客户端兼容；每条 WS 连接仅一个读取循环 |
| T21 | 未确认说话人不能仅靠 member_id 获权；环境音外传和录音保留受明确政策限制 |
| T22 | V5 要求追问、回答、批准、进度和结果均可关联同一任务。当前网页验两种情形：回答仍在等待澄清的旧任务，task_id 与 turn_id 都保持；接着普通文字回复作答，task_id 保持而 turn_id 更换。核对批准所指的计划、执行进度和结果均属于相应轮次；两种情况都不得跨用户串任务 |
| T23 | 执行期间新任务可持久入队；当前任务安全终结后自动调度，重启保留历史但结束旧队列任务；分别验证无计划排队和已有计划等待原机器人。前者在取得分配前页面只显示排队，后者保留已有计划。两者开始执行前都须复查权限与执行条件。另测仅有一台合格空闲机器人且分配已属于任务甲的情形：甲重复调度复用有效分配，任务乙仍排队。未结束且有未知在途动作时保留占用，第 9 节规定的结束事件释放对应分配 |
| T24 | 实际技能目录和环境映射支持通用任务流程；拿杯水例子仅执行已确认的两个业务步骤 |
| T25 | 另一种已支持任务也通过同一流程，不依赖拿杯水专用分支 |
| T26 | 客户隔离、真实机器人动作与恢复证据经过授权联调；模拟测试不代替真机验收 |

修改应用包时核对 pyproject.toml 的包发现、实际 tests/ 路径和依赖规则，不执行示意目录冒充通过。已有代码不等于全部规格落实；实际证据见 acceptance.md，2026-10 的数据边界修订记录注明，当轮未执行新增的 K01—K10。

### 架构变更验收场景

| 编号 | 变更／故障 | 预期边界与实际验证 |
| --- | --- | --- |
| A01 | 更换 LLM 供应商 | 更换适配器／配置，TaskService、Command 归约不改；运行相同候选契约和 T02—T03，拒绝伪造 source_refs 与权限字段 |
| A02 | 增加文字之外的语音入口 | V5 设计要求转写后共用 submit。当前分支用首次受理的输入验两条路径：无会话编号时走 submit，有会话编号时走 message。分别与相应的文字入口核对，确保共用任务受理、授权和状态规则。按 T01、T20—T22 验证输入到客户端收到结果的完整过程。 |
| A03 | 更换 dlv/0 传输实现而保持语义 | domain 不感知 SDK；新适配器跑同一编解码、写入门和反馈契约；T08—T15；改变协议语义另行评审 |
| A04 | 下发期间断线、终态重复、下一任务后到达冲突 | 共用同一 Executor 归约和 TaskService 事务；T11、T13—T15 核对结果未知、正常回执一次推进、历史回执零推进及适用的隔离范围，不设置第二套恢复状态 |
| A05 | 数据库断连、第二进程启动 | T06、T18 验证无记录不下发、双锁及失去执行权期间禁止发送，区分同进程重新取得锁与平台重启；不能用正常启动成功代替 |
| A06 | 登记多台机器人并各自执行 | 每台独立占用；唯一空闲才分配，客户和用户不串任务；历史可查，不声称已实现择优、交接或协作 |
| A07 | 展示事实结果、通知丢失后重查 | TaskView／TaskEvent 均读取同一组持久记录。跨客户不可见，结果未知时不得显示为完成。对同一轮已保存的事件，重复查询应得到一致内容。按第 6 节分别验同轮断开后续查，以及换轮后从头查新轮；旧轮序号不能作为新轮的读取进度。对应 T11、T22、T26。 |

A01—A07 衡量变化影响与故障行为，不以文件个数或主观分数判定优劣。后续开发记录的实际范围见 acceptance.md，不能把部分模拟证据写成全部真机通过；原 V5 规格修订当轮没有重跑这些场景，本次合并也没有重跑。

<a id="decisions"></a>

## 13 待确认决策与真机前置条件

| 编号 | 设计记录中已确认或仍需核实的事项 | 条件未满足时如何处理 |
| --- | --- | --- |
| B1 | 当前机器人实际 hello、brain_skills、waypoint_names、终态反馈样例；断线后可补报哪些指令证据 | 无依据的技能／目标不执行；不承诺无条件自动恢复，不改 dlv/0 补功能 |
| B2 | 自带账号登录已确认；账号创建和登录交互、管理主体、跨客户权限及凭据轮换流程按相关阶段处理 | 数据库边界明确；仅实质影响产品行为的选择在对应实现前确认，内部会话技术由开发者设计验证，不凭全局 token 或 member_id 授权 |
| B3 | 队列规则已确认（第 8 节、R15 和第 9 节）。尚须核实的是排队任务开始执行时如何通知用户。 | 通知方式待定期间仍按已确认的队列规则受理。 |
| B4 | V5 修订时豆包流式 ASR 及播报增量记录见 README；音频外传／保留、正式语音装配和原始 audio／旧 HTTP 完整兼容仍需落实 | 类和路由存在不等于生产可用；未验路径不宣称交互完成 |
| B5 | ASR／大模型实际提供方配置，执行授权及异常处理策略，资料维护权限 | 相应 Port 返回 unavailable／拒绝；可以写接口与测试，但不能声称生产功能完成 |
| B6 | 客户共享或专属部署、具体数据隔离与保留要求、配置上限与响应验收目标 | 不擅自选择部署或宣称性能指标；部署前必须明确 |
| B7 | dlv/0 无跨连接输入幂等键时，用户重复提交的产品处理方式 | 不宣称机器人端输入具备 Web 同等的跨重连幂等保障，不仅凭文字相同自动合并任务 |
| B8 | 未来多机器人并发数、资源占用、交接证据、部分失败与换机策略 | 只保留执行单元与依赖边界，首版不实现或宣传多机器人协同完成 |

R3、R4、R10、R14–R16 和新任务排队行为均已确认。未定事项不是当前需要全部回答的问卷；只有无法从既有要求确定、实质改变功能、权限、兼容性或成本的选择，才在对应实现／启用前集中说明阻碍和建议。低风险内部技术细节由开发者按项目约定处理。数据分类修订不代表未接受的产品建议、代码实施或生产迁移已获批准。

按影响安排解决时间，不把不同类型决策混成全部阻止开发：
- **相关行为启用前：**B2 身份与权限主体、B3 启动通知方式、B4 音频与输出政策、B5 授权／提供方／维护规则、B7 重复输入政策；可先开发明确接口和隔离测试，不能猜测产品行为。
- **真机与部署验收前：**B1 实际协议证据、B6 部署和数据隔离条件，以及上述政策与配置的实际落实。双锁方案是受 B6 约束的技术提案，不因写入 V5 自动成为已批准的部署事实。
- **当前及未来边界：**C1 已支持不同机器人独立执行不同任务、每台单任务及唯一空闲选机。B8 后续仍需设计多机择优、同一任务分工、等待交接、共享资源竞争、换机和部分失败策略；不因 C1 完成而宣称这些能力已有。首期不实现跨主机自动接管和热备。

## 14 与现有仓库的集成边界

旧项目供协议、适配和测试经验参考。ro-agent 的启动装配、配置及测试独立维护，不导入旧平台 TaskService、Agent 回合、记忆、秘书或组织业务及其启动接线（wiring）。实施落点已经是独立 ro-agent 仓库，目录选择不是优雅证明；协议来源记录已在 protocol-provenance.md，协议来源的后续维护须评审。提取定义记录版本并做漂移检查，不能形成无管理的两套词表。

启用新执行链路前，要单独评审接入注册、旧执行器停用、身份绑定和旧任务处理方案；同一 WS 路径只能有一个实际处理器，同一执行单元只能有一个推进者，禁止新旧执行器同时控制同一设备。与旧平台协作优先使用明确接口，不能共写旧任务表或直接访问旧驱动私有状态。

不自动迁移旧未结束任务，不把旧 timeout=failed 或重连即 cancel 的记录当新恢复证据。新表变更须备有可回退方案，按文首迁移规则用更高编号正向实施，不改已执行的脚本，但回滚软件不能撤销物理动作；切换前要核实机器人执行状态。旧业务删除和生产变更不在本次授权范围。

## 15 依据与文档验收

原参考源码核实位置（用于来源追踪，非当前 ro-agent 文件清单）：
- README.md、AGENT.md、CLAUDE.md：当时参考项目的边界、架构开发原则与现有规范；现有行为不自动成为新需求；
- src/domains/robots/dlv_schema.py：协议版本、动作、能力和消息声明；
- src/domains/robots/ws_registry.py、ws_driver.py：hello 解析、command 编码、状态与取消语义；
- src/api/routes/voice_ws.py、src/domains/voice/turn_pipeline.py：WS 路径、认证请求头、语音消息及半双工收尾；
- src/domains/tasks/planner.py、grounding.py、service.py：新计划不使用遗留机械臂动作、实际技能和路点来源；
- src/domains/voice/asr.py、_doubao_asr.py、_qwen_asr.py：已有 ASR 选项与不能当作真实识别的 fake 分支；
- pyproject.toml、docker-compose.yml：现有 FastAPI、Pydantic、asyncpg 与 PostgreSQL 依赖；
- 原参考仓库的架构约定位于 AGENT.md 第 8.1 节。本项目合并前根目录 AGENT.md 的第 1–8 条是 ro-agent 的原架构原则。现行原则见本文第 3 节，覆盖职责、信息隐藏、状态事实、适度抽象与场景验证。

V5 设计稿在此说明旧协议的兼容要求和建议的新实现。旧源码中出现的行为须按已确认需求判断是否沿用。本文的项目工作约定和架构原则按开头及第 3 节执行。尚未取得的部署登记或机器人端资料不能作为已读证据，生产环境怎样上报仍须实际核实。

V5 数据边界修订当时核对的位置与完整性结果见[数据边界清单](docs/data-configuration-boundaries.md)及[核对记录](docs/data-configuration-review.md)。

文档验收要求：一个没有本次聊天上下文的读者，应能复述目标、确认事项和边界，指出代码位置、接口和唯一写入负责人，追踪一次正常任务及一次丢失反馈，明确哪些可开始实现、哪些受 B1—B8 限制，并指出 T01—T26、A01—A07 的实际证据要求。读懂文档不等于运行验收通过，正式开发前仍需用户评审内部技术方案。

## 16 V5 为什么更清晰，以及如何质疑它

### 16.1 V5 相对 V4 的设计取舍

V5 的主张是：**在保持 V4 同等需求、协议兼容和安全恢复约束的前提下，明确决定权、复用状态规则、隔离供应商变化，让开发者更容易解释和验证系统。** 这是可检验的设计改进，不是“V5 已经完美优雅”的保证。V4 本来已有分层、权限和故障证据规则；同名 resources 文件和较多数据对象不证明 V4 重复或错误。V5 补足的是职责交接、写入入口与可验证边界，不能把规格补充说成修复了实际运行缺陷。

### 16.2 一条正常链路与一条故障链路

下面以一项从输入到回执的任务说明流程。假设资料、权限和绑定已经核实。各步注明 V5 流程与当前分支的差异，示例本身不代表真机验收。
1. V5 设计让 Web 文字与机器人语音共用 TaskService.submit。当前首次提交由 submit 保存请求键、任务和首个事件；网页在指定会话中受理新文字或转写完成的新音频时，经 message 按任务状态创建首轮、补答旧任务或开启新一轮。同一客户、发起人和操作使用同一请求键重试相同内容时，不另建任务。机器人语音跨连接重复说出相同文字时，没有可靠的请求键可据以去重，按第 6 节和 B7 处理。
2. 任务服务先在分配事务外读取在线候选资料，再在短事务内复核绑定和连接代次、取得或复用附带资料快照的分配。提交后使用这份分配快照调用 PlannerPort。Preflight 按同一套验证和授权规则检查完整候选并生成依据。
3. 有完整计划时，TaskService 在采纳事务保存不可变计划、检查及授权记录、任务事件和执行安排；等待用户回答或批准时不发指令。V5 流程示意写为保存批准后检查有效授权。当前 decide 在用户点批准时先核实审批资格、计划和版本，用本次批准证据复查该计划，再在写入事务内复核任务版本并保存审批结果及相应记录。下发前还会重新检查。
4. 当前下发前先核对本任务持有原目标机器人的分配，等批准期间已释放的分配须先按原绑定重新取得。V5 原设计在 dispatch_next 中原子取得执行槽，提交后由 Executor 调用 RobotPort.send。当前由 TaskService 发起下发，用 Executor.prepare 准备指令，在相应事务保存 PREPARED、复查后标记 DISPATCHING；提交后由 TaskService 调用机器人接口发送一次。
5. 认证读取循环收到 cmd_status 后调用 on_robot_event。Executor.apply_event 核验原指令，domain 归约结果；TaskService 在同一事务保存 RobotEvent、Command、单元游标、Task 和 TaskEvent。
6. 在本例的正常串行路径，第一步有可靠成功证据后才准备下一步。当前还允许用户在符合恢复条件的暂停任务中明确跳过相应步骤并继续，跳过记录单独保存，不能写成动作成功。用户视图和回复读取持久记录。

故障例：第一条指令可能已经发出，此时有效命令连接断开。按第 9 节结束对应任务并释放精确分配，保留指令结果未知。重连后合法终态只更新原指令证据，不再发送原计划的下一步。回执超时也不能凭位置或之后的成功消息自动重发。实例重启波及全部未结束任务，范围与单台断线不同。

### 16.3 与架构原则的对照和代价

| 原则／V4 需要澄清处 | V5 具体决定 | 收益与代价 | 如何反驳或验证 |
| --- | --- | --- | --- |
| 高内聚：协调、执行、恢复之间的状态交接未完全写清 | TaskService 是任务用例入口；Executor 提供生命周期变化；domain 决定合法变化 | 明确谁组织一次原子更新；代价是入口需认真分解，不能把全部算法堆在 TaskService | 若任务入口开始解析协议、供应商响应或每种技能，违反第 3 节；T10—T18 验证原子推进 |
| 信息隐藏：流程分层本身不足以隔离变化 | 只在真正外部依赖处用 Port，内部直接协作；协议与 SDK 留在适配器 | 替换依赖不扩散至核心；代价是维护契约及适配测试 | A01、A03 若需要改业务状态规则且没有语义变化，说明边界失败 |
| 统一事实：协调器和执行器同时涉及状态与结果 | 变化集合在唯一用例事务落库；TaskEvent 为投影，不建设第二套执行状态 | 重复反馈、通知丢失不造成两套结果；代价是定义事务及游标 | T11、A04、A07；若回调分别提交 Command 与 Task，中断后不一致，设计未落实 |
| 模型隔离：候选格式中有 source_refs，虽要求核验仍易混淆 | 模型提出 step_id、action、args 和 depends_on，服务端接地后生成 source_refs | 消除“模型引用就是证据”的误用；代价是维护真实能力与环境资料 | A01 伪造引用、技能、身份均不能产生可执行计划；服务端资料本身也要核实来源 |
| 适度抽象：把文件、对象、接口、表混为一谈易误判复杂度 | 明确逻辑对象可嵌套／合表；每个任务保留单个执行单元；不引入通用注册平台 | 结构完整而不机械分服务；代价是必要实体和事务仍然不少 | 每个对象都能对应当前证据／恢复／权限需求；不能以少表为理由删 T06、T16、T17 |
| 故障一致性：单独 recovery 文件可能被实现成旁路 | recover 复用单任务结束方法，迟到证据与正常反馈共用 Executor 和 domain | 减少旁路规则；代价是所有故障仍要逐项覆盖 | T13—T15、A04；辅助文件数量无关，是否有独立状态决定权才关键 |
| 需求相称：未来规模和首期部署不能混写 | B8 暂缓同一任务的多机协作与择优，B6 约束首期双锁部署；不开发热备／自动接管 | 首期成本集中在已确认闭环；代价是未明的物理状态可阻碍相应机器人的新任务，跨机接管需要运维 | T18、T23、A05—A06；系统不能宣称高可用或多机协同完成 |
| 早验证 | P0 先贯通实际业务入口和最短链路，各阶段补足协议、故障、存储和真机证据 | 可及早发现接线问题；必须写清实际依赖、输入及各阶段证据范围 | P0 仅覆盖所测路径；P5 逐项核对 T 和 A，真机由实际反馈证明 |

### 16.4 审查时重点追问

- TaskService 保持用例和事务协调职责，解析协议、供应商响应与技能细节交给对应模块。内部可以拆用例文件，但不能建彼此回调的状态写入者。看实际调用和依赖来判断。接入层与业务层都可以有 resources，检查是否重复作出维护或授权决定。
- 审查状态和记录时，逐项指出它保存的是哪一项任务、指令、批准或执行证据。涉及两把锁或替代方案时，按第 8 节“首版唯一执行权的实现方案”核对故障场景及证据。
- 重新规划须生成新版本、重新检查和授权。ReAct 或通用多 Agent 编排不自动取得在途动作的执行权。不同机器人可以各自执行；分工、交接、择优和共享资源仍属 B8。
- dlv/0 没有已核实的指令历史查询保障。旧指令缺证据时保留未知；如果业务不能接受，应明确讨论协议或产品条件，不让模型猜测执行结果。
- 独立仓库本身不能证明解耦。核对独立启动、实际依赖、数据所有者及 A01–A07 的结果；模拟通过、文档修订或目录重排都不能用作正式性能、真机或架构评估的证据。

### 16.5 依据和对外讲解方式

上述决定是对 [第 3 节架构原则](#architecture) 的具体应用。理论依据为 [IEEE SWEBOK 的设计原则](https://ieeecs-media.computer.org/media/education/swebok/swebok-v4.pdf)（关注点分离、信息隐藏、接口与实现分离、耦合／内聚）、[Parnas 的模块划分论文](https://www.cs.lafayette.edu/~gexia/cs301/resources/parnas.html)（隐藏容易变化的决定）、[SEI ATAM](https://www.sei.cmu.edu/library/architecture-tradeoff-analysis-method-collection/)（从业务目标和具体场景分析权衡）及 [YAGNI](https://martinfowler.com/bliki/Yagni.html)（不提前实现推测能力，但保持可修改性）。另见 [SWEBOK 架构知识入口](https://www.computer.org/education/bodies-of-knowledge/software-engineering)。这些资料支持审查方法。使用检查单不能据以宣称已完成正式 ATAM 评估或符合全部引用标准，项目结论须有实际证据。

向别人介绍时可以说：“V5 让模型负责候选规划，让同一套代码负责检查和事实推进；TaskService 把指令与任务变更放在一次事务里，外部协议和供应商通过适配器隔离。它保留物理执行必要的未知与恢复证据，推迟未来协同算法。我们将用换模型、换传输、重复反馈和断线恢复场景验证这些边界，目前这是可检验的设计方案。”

请同时说明代价：需要资料维护与数据库事务，首期固定主机单实例，没有高可用接管，结果未知时不保证任务自动完成。避免说“减少几份文件就是优雅”“已经消灭所有耦合”或“任何故障都能自动恢复”。

<a id="history"></a>

## 修订与验证记录

以下按时间记录各次修订在当时核对了什么。分支名称、端口、开关、阶段测试和本机部署状态均带有时间范围。

**2026-10-12 至 10-15 · V5.1。** 原基线日期 10 月 12 日。10 月 14 日以 60ac3e2 核对源码，沿用原文件名和测试编号，补充 R14、业务数据与配置的归属、生效和迁移契约；10 月 15 日补充 R15、R16。普通账号、客户成员、机器人登记和客户政策以数据库为目标信息源；部署参数和秘密仍由部署配置管理。两次文档修订均未实施动态管理或做运行验收。字段清单的维护位置见第 11 节，当时的开发顺序见[专项计划](docs/superpowers/plans/2026-10-14-data-configuration-boundaries.md)。审查在相同保障下比较职责、变更影响和决定权，每次记录所审核的版本和范围。

**2026-11-04 · C1 第一段（恢复 Mac 2026-10-17 的 S1–S4）。** 当时允许多台登记。新任务和还没有计划的澄清回答，先读 Dlv0Robot 的实际连接，再由 Resources 按客户、绑定和连接代次整理资料。过滤停用、隔离与旧连接，返回前复核连接；数据库里的历史在线标记不能代替当前连接。调度只数零／一／多个候选，不比较技能或占用机器人。无候选或多个候选时保存任务和原因、正常返回，不调用模型或下发。能力、地点、就绪和权限交给 Preflight。已有计划按快照绑定固定目标。这个阶段没有自动改派、上线后自动重新规划，也没有新增重试按钮。

当时单机资料入口共用默认目标检查，单执行槽、物理指令协议和数据库结构沿用旧版，尚无多机舰队管理。重启保留未知指令、不重发、核对补报；第 17 步才改为重启结束旧任务。

**2026-11-04 · C1 第二段及网页响应修正。** 第 5–8 步恢复 Mac 0A–0E。迁移 0008 使尚无计划的任务也能持久保存分配，保留旧历史及客户、机器人外键。调度在已有名额的行锁内选机、排序和分配，执行模块仅推进已有分配。当时正常受理任务后，未取得分配就返回排队，页面不显示尚未生成的计划。数据库写入失败直接报错。重复调度复用本任务的分配。前一单可靠结束后，后台自动规划下一单；澄清、等批准、规划失败及尚未下发时的取消或检查失败均释放名额。可能已发且结果不明时，当时保留占用。迟到的模型结果不能复活旧任务或释放下一单。早期请求只等待本任务的模型调用，不等待或接收他单的结果和错误。那时重启后未发送的任务先排队，待机器人重连再检查和推进；尚未恢复完整多机并行，也未实施第 17 步。该段没有迁移常用平台数据库或切换服务。

随后网页改为输入持久化即返回任务编号，后台规划。第 1 节给出页面显示和两个停止入口的约定；已发动作仍须等可靠终态。机器人语音保留原响应时机，共用受理与调度。见[第二段验收](docs/acceptance.md#c1-segment2)、[网页修正](docs/acceptance.md#chat-stop-20261104)。

**2026-11-04 · C1 第四段。** 第 13–16 步恢复 Mac M1–M4 已确认行为，迁移 0009 保留原活动占用，给各台机器人独立分配编号。短事务核对分配，模型和网络在事务外等待；清理正在规划的工作前，在同一个短事务内重读当前任务与分配，不能用旧队列扫描结果取消新工作。最终结果写入必须完成收尾，不能误取消并丢失异常。A 等待、取消、断线、超时或回执冲突不能拖住 B。该段恢复的是 Mac 已确认的行为，未作源码逐字相同的声明。旧 M4 的中途重启续做没有恢复，第 17 步另行实施。见[第四段验收](docs/acceptance.md#c1-segment4)。

**2026-11-04 · C1 第五、六段。** 第 17–19 步恢复重启时结束全部旧任务，包括动作开关关闭时；数据库收尾失败不开服务。第五段逐一核对模型错误、澄清、不支持、非法输出、授权拒绝和成功六种结果。结果写入数据库后、规划调用尚未返回时，后台扫描不得误取消该调用；另验用户真正停止任务和服务关闭仍然有效。第五段当时未部署到常用平台。第 20–24 步恢复 Mac 10 月 21 日确认的停用规则，复用同一结束方法处理机器人停用，覆盖 10 月 15 日较窄的机器人停用规则。地图和移动消息的格式依据是当时已拉取的真机代码。实际核对使用本地模型接口与模拟机器人，观察到的行为是：身份和状态分开，首个状态到第一个 10 秒周期才发送，地图、航点、数量与 loaded 同报，反馈即时；沿用了移动、取消、重复指令与 progress（执行进度上报）的行为。这些是当时的平台记录，真机和真实模型没有据此验收；第六段结束时尚未实施第 25–28 步。见[第五段](docs/acceptance.md#c1-segment5)、[第六段](docs/acceptance.md#c1-segment6)。

**2026-11-04 · C1 第七段。** 第 25–27 步及用户选定的误暂停补修分别核对。首次、重连和重复 hello 的同一帧字段共用接收时间；核对舰队刷新、历史显示和地图隔离。另测 A 的忙闲缺失、未知或过期，同时 B 唯一空闲的三种组合，逐一核对 B 的规划、发送和成功回执。已发动作等待回执，真正发下一条前才核对最近上报的状态、时效和权限。阶段全套 469 项通过，使用模拟模型和机器人，当时未启动或切换 18763、未执行第 28 步。见[第七段验收](docs/acceptance.md#c1-segment7)。

**2026-11-05 · 恢复分支与部署。** 当时整合 recovery/mac-20261016、用户确认的 Windows 网页交互修改、原 Luna 分支的配置、请求适配及测试，并保留了执行中误暂停修复，目标为原 feat/robot-agent-v1 基线。第 1–27 步按当时确认的最终要求核对；第 28 步已部署至 ro-agent-mac-recovery-20261105-105205；当时 18763 已切换到该发布副本，保留 Luna、动作政策、执行及外部调用开关。保存与合并时没有重启服务。历史计划存于 docs/superpowers/plans/，各段按当时获准的 C1 总纲与阶段授权实施。当时的文档分别记录合并后全套 478 项，以及加 1 项首次上报补测后共 479 项，另有 10 次数据库断线检查通过；Mac 原 829 项源码不全，未原样重跑。旧 codex/formal-luna-enable 本地分支已删除，旧发布和 Git 归档只用于回退。该次记录还注明工作区有未提交内容、完整源码另有本机备份且当轮未新建提交或推送。当时另列 Windows 官方语音识别接入和取得任务编号前关页丢失停止意图，属于当时待办。见[最终核对](docs/acceptance.md#recovery-final-20261105)。

**后续源码对照。** 提交 7067fff 将任务错误改为停止推进，0d4c0c5 更改有效命令连接断开时的处理。批准首次开始前的时限见 ac96486；文字追问归入普通回复见 a2cb286。本次对照的工作区分支为 feat/business-main-loop，提交基线为 7efe253。文中“当前分支”指这次核对时的工作区源码。本次合并的检查对象是文件和源码，未据此更新正式部署、真机或运行验收成绩。
