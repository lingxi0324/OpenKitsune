"""okmem 4014 只读 HTTP 端点工具定义。

这些工具把本地 fusion-memory / okmem 服务（默认 http://127.0.0.1:4014，
端口可用 OPENKITSUNE_OKMEM_SERVICE_PORT 覆盖）的**只读端点**注册为正式工具，
Agent 可直接调用，避免再用 bash_start + curl / Invoke-RestMethod 盲试接口
（历史日志中曾出现连续 14 次端点探测的重复循环）。

**已实测可用**的端点：
- ``GET /stats``           服务规模统计（total_docs / dim / 数据路径）
- ``GET /health``          服务健康状态
- ``GET /memory/core``     核心记忆（chars_used / chars_limit）
- ``GET /recent?limit=``   最近写入条目（按 id 降序）
- ``GET /memory/list``     记忆列表（响应较大，工具会截断返回）
- ``GET /xuan-yi/stats``   玄医图谱统计（graph_nodes / graph_edges）
- ``GET /search``          混合语义搜索
- ``POST /analyze``        玄医语义分析（text → 脏腑/症状/舌脉标签，只读计算）

**刻意未做成工具**的端点（避免误导 Agent 再试）：
- ``/synthesis``：请求格式未公开，多种变体均 422，暂不注册
- ``/memory/stats``、``/api/stats``、``/ping``：404 不存在
- ``/recall``：422（参数格式未公开）

与 `MEMORY_TOOLS` 中走 okmem 库的 okmem_* 工具互补：库工具做语义化
六池回忆 / 知识搜索；本族工具直连本地 HTTP 服务做只读诊断与检索。
"""

OKMEM_HTTP_TOOLS = [
    {
        "name": "okmem_service_stats",
        "category": "Memory",
        "description": (
            "Query the local okmem / fusion-memory service (127.0.0.1:4014) for "
            "scale statistics and health: total docs, embedding dim, data path, "
            "and service status. Use instead of probing endpoints with bash_start."
        ),
        "detail": """读取 okmem 服务（4014）的规模与健康信息。

**返回**：`total_docs`（记忆文档总数）、`dim`（向量维度）、
`path`（数据根目录）、`status`（loaded/…）以及 `/health` 的服务状态。

**用途**：
- 需要确认记忆服务是否在线、规模多大
- 排查记忆缺失时先看 total_docs 是否异常
- 不要用 bash_start + Invoke-RestMethod 去探测 /stats /health 等端点，
  直接调用本工具""",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "okmem_memory_core",
        "category": "Memory",
        "description": (
            "Read the okmem core memory block: entries, total, chars_used and "
            "chars_limit. Use when checking what is pinned as core/essential memory."
        ),
        "detail": """读取 okmem 核心记忆块。

**返回**：`entries`（核心记忆条目）、`total`、`chars_used` / `chars_limit`
（已用 / 上限字符数）、`rendered`（渲染文本）。""",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "okmem_memory_recent",
        "category": "Memory",
        "description": (
            "List the most recently written okmem memories (id + text) with "
            "optional limit and offset. Use to see what the memory system has "
            "stored lately, newest first."
        ),
        "detail": """列出最近写入的 okmem 记忆条目（按 id 降序，即最新的在前）。

**参数**：
- `limit`：返回条数（默认 10，最大 50）
- `offset`：跳过前 N 条（默认 0）

**返回**：`[{id, text, …}, …]`。

**用途**：检查"最近记了什么"、定位具体记忆 id（供后续工具引用）。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "返回条数（默认 10，最大 50）",
                    "default": 10,
                },
                "offset": {"type": "integer", "description": "跳过前 N 条（默认 0）", "default": 0},
            },
        },
    },
    {
        "name": "okmem_memory_list",
        "category": "Memory",
        "description": (
            "List okmem memories via the /memory/list endpoint (id + text). "
            "Response can be large, so results are truncated server-side. "
            "Prefer okmem_memory_recent for 'what was stored lately'."
        ),
        "detail": """分页读取 okmem 记忆列表（/memory/list）。

**注意**：
- 端点响应较大，工具会截断到固定上限再返回
- 查看"最近写了什么"请优先用 `okmem_memory_recent`（更快、更小）
- 本工具用于需要完整记忆清单或按页浏览的场景""",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数（默认 10，最大 20，超出客户端截断）",
                    "default": 10,
                },
            },
        },
    },
    {
        "name": "okmem_xuan_yi_stats",
        "category": "Memory",
        "description": (
            "Get xuan-yi (TCM + metaphysics) knowledge graph statistics from "
            "okmem: available flag, data dir, graph_nodes and graph_edges. "
            "Use when checking the 玄医融合知识库 is loaded."
        ),
        "detail": """读取玄医融合知识库（xuan-yi）的图谱统计。

**返回**：`available`（是否可用）、`dir`（数据目录）、
`graph_nodes`（图谱节点数）、`graph_edges`（图谱边数）。

**用途**：检查玄医知识库是否加载、规模是否正常（851 节点 / 459 边为基准）。""",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "okmem_http_search",
        "category": "Memory",
        "description": (
            "Direct hybrid search over the okmem service HTTP endpoint "
            "(vector + keyword). Complements okmem_search (library path) with a "
            "raw HTTP query against 4014. Returns matching memories with scores."
        ),
        "detail": """直连 okmem HTTP 服务的混合检索（/search）。

**参数**：
- `query`：搜索关键词或问题（必填）
- `limit`：最多返回条数（默认 5，最大 10）

**返回**：`{results: [{id, score, text, …}]}`。

**说明**：与 `okmem_search`（走 okmem 库）结果互补；当库路径异常或
需要核对 HTTP 侧数据时使用本工具。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词或问题"},
                "limit": {
                    "type": "integer",
                    "description": "最多返回条数（默认 5，最大 10）",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "okmem_analyze",
        "category": "Memory",
        "description": (
            "Run the xuan-yi semantic analysis on free text via the okmem HTTP "
            "service (/analyze): extracts meta tags, TCM elements, zangfu, "
            "symptoms, tongue and pulse features. Read-only computation, does "
            "not write memories."
        ),
        "detail": """对一段文本做玄医语义分析（/analyze，只读计算）。

**参数**：
- `text`：待分析的文本（必填）
- `mode`：分析模式（默认 "quick"）

**返回**：`{text, meta_tags, med_tags, elements, zangfu, symptoms, tongue, pulse, …}`。

**用途**：把症状/医案/日常描述映射到中医与玄学标签体系；结果可直接
用于知识图谱检索与叙事编织。""",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待分析的文本"},
                "mode": {
                    "type": "string",
                    "description": "分析模式（默认 quick）",
                    "default": "quick",
                },
            },
            "required": ["text"],
        },
    },
]
