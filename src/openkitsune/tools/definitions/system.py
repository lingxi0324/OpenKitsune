"""
System 工具定义

包含系统功能相关的工具：
- ask_user: 向用户提问并等待回复（暂停执行）
- enable_thinking: 控制深度思考模式
- get_session_logs: 获取会话日志
- get_tool_info: 获取工具详细信息
- generate_image: AI 生成图片
- set_task_timeout: 调整任务超时策略
- get_workspace_map: 获取工作区目录结构和关键路径
"""

SYSTEM_TOOLS = [
    {
        "name": "ask_user",
        "category": "System",
        "description": (
            "Ask the user one or more questions and PAUSE execution until they reply. "
            "Use when: (1) critical information is missing, (2) task is ambiguous and needs "
            "clarification, (3) user confirmation is required before proceeding.\n\n"
            "Do NOT put questions in plain text — only this tool triggers a real pause. "
            "When questions have choices, ALWAYS provide options. Supports both single-select "
            "and multi-select via allow_multiple. For multiple related questions, use the "
            "questions array to ask them all at once.\n\n"
            "Do NOT ask questions when:\n"
            "- The task is clear enough to proceed\n"
            "- You can make a reasonable assumption and proceed\n"
            "- The question is trivial (e.g., confirming obvious next steps)\n"
            "- You're in the middle of execution and asking would break flow\n\n"
            "NEVER put questions in plain text responses — only this tool triggers a real "
            "pause and waits for user reply. Questions in text will be ignored."
        ),
        "detail": """向用户提问并暂停执行，等待用户回复。支持单个问题和多个问题。

**何时使用**：
- 关键信息缺失（如：路径、账号、具体目标不明确）
- 任务有歧义，需要用户澄清
- 需要用户确认后才能继续（如：危险操作、多选方案）

**单个简单问题**：
- 使用 question + options 即可

**多个问题 / 复杂问题**：
- 使用 questions 数组，每个问题可以独立配置选项和单选/多选
- question 字段作为总体说明或标题

**选项（options）**：
- 当问题有有限个选项时（如二选一、多选一），**必须**提供 options 参数
- 用户可以直接点选，不需要手动输入
- 默认是单选（allow_multiple=false），如需多选请设置 allow_multiple=true
- 例如单选："确认还是取消？" → options: [{id:"confirm",label:"确认"},{id:"cancel",label:"取消"}]
- 例如多选："需要安装哪些功能？" → options: [...], allow_multiple: true
- 用户也可以选择"其他"手动输入，无需在 options 中包含"其他"选项

**重要**：
- 调用此工具后，系统会立即暂停当前任务的执行循环
- 用户回复后，系统会在保留上下文的情况下继续执行
- **不要**在纯文本回复中提出问题然后继续执行——文本中的问号不会触发暂停
- 不需要提问的场景：闲聊/问候、简单确认、任务总结""",
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "单个问题文本，或多问题时的总体说明/标题",
                },
                "options": {
                    "type": "array",
                    "description": "单个问题的选项列表（简单模式）。当使用 questions 数组时，选项放在各问题中。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": "选项唯一标识（会作为用户回复内容）",
                            },
                            "label": {
                                "type": "string",
                                "description": "选项显示文本",
                            },
                        },
                        "required": ["id", "label"],
                    },
                },
                "allow_multiple": {
                    "type": "boolean",
                    "description": "单个问题的选项是否允许多选（默认 false = 单选）。使用 questions 数组时在各问题中设置。",
                    "default": False,
                },
                "questions": {
                    "type": "array",
                    "description": "多个问题列表。用于一次性问多个相关问题，每个问题可以有自己的选项和单选/多选设置。",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": "问题唯一标识（用于匹配用户回复）",
                            },
                            "prompt": {
                                "type": "string",
                                "description": "问题文本",
                            },
                            "options": {
                                "type": "array",
                                "description": "此问题的选项列表",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {
                                            "type": "string",
                                            "description": "选项唯一标识",
                                        },
                                        "label": {
                                            "type": "string",
                                            "description": "选项显示文本",
                                        },
                                    },
                                    "required": ["id", "label"],
                                },
                            },
                            "allow_multiple": {
                                "type": "boolean",
                                "description": "是否允许多选（默认 false = 单选）",
                                "default": False,
                            },
                        },
                        "required": ["id", "prompt"],
                    },
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "enable_thinking",
        "category": "System",
        "description": "Control deep thinking mode. Default enabled. For very simple tasks (simple reminders, greetings, quick queries), can temporarily disable to speed up response. Auto-restores to enabled after completion.",
        "detail": """控制深度思考模式。

**默认状态**：启用

**可临时关闭的场景**：
- 简单提醒
- 简单问候
- 快速查询

**注意**：
- 完成后会自动恢复默认启用状态
- 复杂任务建议保持启用""",
        "input_schema": {
            "type": "object",
            "properties": {
                "enabled": {"type": "boolean", "description": "是否启用 thinking 模式"},
                "reason": {"type": "string", "description": "简要说明原因"},
            },
            "required": ["enabled", "reason"],
        },
    },
    {
        "name": "get_session_logs",
        "category": "System",
        "description": "Get concise current session logs. Use for command failures and recent operation status. This is not the full LLM debug trace.",
        "detail": """获取当前会话的系统日志。

当命令执行失败、遇到错误、或需要了解之前的操作结果时，可调用此工具查看最近会话日志。

**日志通常包含**:
- 命令执行详情
- 错误信息
- 系统状态

这不是完整的 LLM 调试 trace；默认会过滤 DEBUG 和大上下文调试日志，避免把内部实现噪音带回对话。

**使用场景**:
1. 命令返回错误码
2. 操作没有预期效果
3. 需要了解之前发生了什么""",
        "input_schema": {
            "type": "object",
            "properties": {
                "count": {
                    "type": "integer",
                    "description": "返回的日志条数（默认 20，最大 200）",
                    "default": 20,
                },
                "level": {
                    "type": "string",
                    "enum": ["DEBUG", "INFO", "WARNING", "ERROR"],
                    "description": "过滤日志级别（可选，ERROR 可快速定位问题）",
                },
                "include_debug": {
                    "type": "boolean",
                    "description": "是否包含 DEBUG/LLM DEBUG 日志（默认 false，仅排查内部问题时开启）",
                    "default": False,
                },
            },
        },
    },
    {
        "name": "get_tool_info",
        "category": "System",
        "description": "Get system tool detailed parameter definition (Level 2 disclosure). When you need to: (1) Understand unfamiliar tool usage, (2) Check tool parameters, (3) Learn tool examples. Call before using unfamiliar tools. NOTE: This is for system TOOLS (bash_start, browser_navigate, etc.). For external SKILL instructions (pdf, docx, etc.), use get_skill_info instead.",
        "detail": """获取系统工具的详细参数定义（Level 2 披露）。

**适用场景**：
- 了解不熟悉的工具用法
- 查看工具参数
- 学习工具示例

**建议**：
在调用不熟悉的工具前，先用此工具了解其完整用法、参数说明和示例。""",
        "input_schema": {
            "type": "object",
            "properties": {"tool_name": {"type": "string", "description": "工具名称"}},
            "required": ["tool_name"],
        },
    },
    {
        "name": "generate_image",
        "category": "System",
        "description": (
            "Generate an image from a text prompt using the configured image model API, "
            "saving to a local .png file.\n\n"
            "STRICT: Only use this tool when the user explicitly asks for an image. "
            "Do NOT generate images 'just to be helpful'.\n\n"
            "Use when user asks for image generation, posters, illustrations, or visual "
            "concepts that must be rendered as an actual image file. "
            "Do NOT use for data visualizations (charts, plots, tables) — generate those "
            "via code instead."
        ),
        "detail": """文生图：根据提示词生成图片并保存为本地 PNG 文件。

说明：
- 使用配置中心的图片生成端点，支持 DashScope 和 OpenAI Images 兼容接口。
- 未指定端点时按优先级调用，并在失败后自动切换到下一个已启用端点。
- 旧版 `DASHSCOPE_API_KEY` 配置在没有图片生成端点时仍可兼容使用。
- 生成结果会返回一个临时 URL（通常 24 小时有效），本工具会自动下载并落盘到本地文件。

输出：
- 返回 JSON 字符串，包含 `saved_to`（本地路径）与 `image_url`（临时链接）。

交付：
- 如需把图片发到 IM，请再调用 `deliver_artifacts`，并以回执作为交付证据。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "正向提示词（期望生成的内容）"},
                "endpoint": {
                    "type": "string",
                    "description": "图片生成端点名称（可选；不填则按配置优先级自动选择并故障转移）",
                },
                "model": {
                    "type": "string",
                    "description": "临时覆盖端点默认模型（可选）",
                },
                "negative_prompt": {"type": "string", "description": "反向提示词（可选）"},
                "size": {
                    "type": "string",
                    "description": "输出分辨率，支持 宽*高 或 宽x高；不填使用端点默认值",
                },
                "quality": {
                    "type": "string",
                    "description": "生成质量（可选，如 low/medium/high/hd）",
                },
                "style": {"type": "string", "description": "生成风格（可选，如 vivid/natural）"},
                "prompt_extend": {
                    "type": "boolean",
                    "description": "是否启用提示词智能改写（默认 true）",
                    "default": True,
                },
                "watermark": {
                    "type": "boolean",
                    "description": "是否添加水印（默认 false）",
                    "default": False,
                },
                "seed": {
                    "type": "integer",
                    "description": "随机种子（0~2147483647，可选）",
                },
                "output_path": {
                    "type": "string",
                    "description": "保存路径（可选）。不填则保存到 data/generated_images/ 下自动命名",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "set_task_timeout",
        "category": "System",
        "description": "Adjust current task timeout policy. Use when the task is expected to take long, or when the system is too aggressive switching models. Prefer increasing timeout for long-running tasks with steady progress; decrease to catch hangs sooner.",
        "detail": """动态调整当前任务的超时策略（主要用于避免“卡死检测”误触发）。\n\n- 本项目的超时重点是：**检测无进展卡死**，而不是限制长任务。\n- 你可以在长任务开始前，或发现任务被频繁触发超时警告时，调高超时秒数。\n\n注意：该设置只影响当前会话正在执行的任务，不影响全局配置。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "progress_timeout_seconds": {
                    "type": "integer",
                    "description": "无进展超时阈值（秒）。连续超过该时间没有任何进展则触发超时处理。建议 600~3600。",
                },
                "hard_timeout_seconds": {
                    "type": "integer",
                    "description": "硬超时上限（秒，0=禁用）。仅最终兜底。",
                    "default": 0,
                },
                "reason": {"type": "string", "description": "简要说明调整原因"},
            },
            "required": ["progress_timeout_seconds", "reason"],
        },
    },
    {
        "name": "get_workspace_map",
        "category": "System",
        "description": "获取工作区目录结构和关键路径说明。涉及系统文件（日志/配置/会话/媒体/截图等）时先调用此工具了解目录布局。",
        "detail": """获取工作区的完整目录结构和关键路径说明。

**返回内容**：
- 工作区根目录下的核心目录结构（data/, logs/, skills/, mcps/ 等）
- 各目录的用途说明
- 关键文件路径（配置文件、日志文件、会话文件、媒体文件等）

**适用场景**：
- 需要查找日志文件位置（如 data/logs/）
- 需要了解配置文件在哪里（如 .env, data/mcp/）
- 需要定位截图/媒体文件（如 data/screenshots/）
- 需要了解会话历史存储位置
- 用户问"XX文件在哪"时

**建议**：
- 涉及文件系统操作前先调用此工具，避免盲目搜索
- 返回结果会根据实际存在的目录动态生成""",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "get_spatial_context",
        "category": "System",
        "description": (
            "获取当前用户的近似空间上下文：城市级位置、时区、当地时间和网络环境。"
            "位置精度通常为城市级，其误差由 accuracy_radius_km 给出；lat/lng 只是"
            "近似中心点。status='ok' 时才可使用位置；status='degraded' 或 'unknown' "
            "时不要猜测用户位置。time_of_day='late_night' 表示用户可能正在休息。"
        ),
        "detail": """获取当前用户的近似空间上下文。

**返回字段**：
- 位置：city / region / country / latitude / longitude / accuracy_radius_km
- 时间：timezone / local_time_iso / local_hour / time_of_day
- 网络：isp / org / is_mobile / is_proxy_or_vpn
- 质量：status（ok / degraded / unknown）/ degraded_reason / is_stale
- 来源：source（manual / request_ip / host_egress / wifi_bssid）/ accuracy_source

**使用规则（重要）**：
1. 先看 `source`：`manual` 可直接使用；`wifi_bssid` 是 Wi-Fi 指纹定位，精度通常几十米，
   比 IP 可靠；`request_ip` / `host_egress` 是 IP 推断，只能使用“大概/附近”措辞。
2. `status != "ok"` 时，位置不可用：不要编造城市，也不要根据语言/时区反推。
3. `is_proxy_or_vpn=true` 时，位置与当地时间均不可靠，不要使用。
4. `time_of_day="late_night"` 时，回复宜轻短，可适当关心用户休息。
5. 用户自述的位置优先于本工具的推断结果。

**适用场景**：
- 需要判断用户所在时区、当地作息（深夜/工作时间）时
- 回复中适合自然带一句本地化关心时
- 用户询问“现在几点”“我这边天气”等需要本地时空基准的问题

**不适用场景**：
- 用户明确告知了自己的位置
- 位置与当前任务无关时，不必主动查询（避免无谓的网络请求）""",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
]
