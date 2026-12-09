# Issue #103：网站身份冲突分类、Muse 复核路由与剩余任务拆分

**日期：** 2026-12-08（PT） · **关联 Issue：** #103 · **基线提交：** `main` `d121753`（PR #109 已合并）
**性质：** 纯分析与实施拆分文档（不含业务代码改动，不触发生产写入、抓取或付费调用）。

---

## 1. 背景与现状盘点

### 1.1 Issue #103 的现状

- **已完成（PR #109，替代已关闭草稿 PR #72）：** 离线确定性身份比对核心 [backend/scrapers_v2/identity.py](../../backend/scrapers_v2/identity.py)（`identity.v1`）、私有 JSONL 清单报告入口 [scripts/check_website_identity.py](../../scripts/check_website_identity.py) 及 21 个合成反例测试 [tests/scrapers_v2/test_identity.py](../../tests/scrapers_v2/test_identity.py) 已合入 `main`。计划文档与规则此前已通过 #71/#73 合入。
- **仍未完成的三块工作：**
  1. **普通 HTML 页面的证据**：当前 `identity.v1` 仅解析单一、同名同站的 schema.org `Church` JSON-LD 节点；大多数教会网站没有该结构化标记，地址和电话位于普通可见 HTML（页脚、联系页、`<address>`、`tel:` 链接等）。
  2. **身份冲突转给 Muse 处理**：明确身份冲突（地址/电话不符、匹配多个教堂、证据自相矛盾）如何分类、如何对接现有 Muse 队列（`drive_sync.py` / `BRIEF_v3.md`）并避免破坏既有发布与校验不变量。
  3. **2,543 个候选的私有报告**：对 [docs/crawler_vs_muse_2026-11-03.md](../crawler_vs_muse_2026-11-03.md) 统计的 2,543 个有网站的 Muse 候选产出离线身份评估报告（私有存储、仅计数 stdout、明确区分已存档与未存档分母）。

### 1.2 `#89–#98` 的 `programs.py` 是否已覆盖 `#72` / `#103`？

结论：**部分互补，未完全覆盖**，两者职责与失败模式不同，不应互相替代：

| 维度 | `programs.py` (`site_is_this_church` / `in_site_scope`，#90/#95/#98) | `identity.py` (`check_identity`，#109 / #103) |
|---|---|---|
| **目标** | 防止儿童/青少年项目把宗派总站、政府站、异地同名教会或其他堂点的项目错配给当前教会 | 为到访信息提取和目录清洗提供**可审计的身份证据**，将明确矛盾升级给 Muse |
| **策略** | **Fail-closed（缺证据即不显示）**：写入 `church_program_extractions.status = 'unconfirmed_site'` 并清空该项目展示 | **Fail-open on missing, fail-closed on conflict**：明确矛盾才拦，缺可比字段允许提取但标为“身份未核实”（计划 §3 PR 2） |
| **输入信号** | 名称特征词（含 `_COMMON_NAME_WORDS`、缩写/拼写归一化）、城市/街道词、`site_shared_by >= 10`、`.gov/.mil`、异州/加拿大/澳洲邮编、子路径作用域 `in_site_scope` | 站点域名绑定、完整门牌地址精确比对、10 位电话比对；尚未覆盖普通 HTML 与跨教堂碰撞 |
| **审计与路由** | 无 SHA-256 证据指纹，不区分“缺证据”与“明确冲突”，不产出 Muse 复核工单 | 强制绑定 `raw_sha256`、`reference_sha256`、`source_url`、`fetched_at`、`checker_version`；产出 counts-only 日志与私有冲突报告 |
| **可复用资产** | `page_text()`（含 `_NOT_XML` 控制字符清洗、保留页脚/导航可见文本）、`_US_POSTCODE`/`_AU_POSTCODE`/`_POSTCODE_CA`、`SHARED_SITE_LIMIT=10`、`in_site_scope()` | 搭配 [muse_handoff/validate_returns.py](../../muse_handoff/validate_returns.py) 的 `street_key()` / `street_tokens()`（门牌+完整街名+方向/后缀/序数词规范化） |

### 1.3 现有 Muse 流程与数据格式盘点

依据 [analytics/README.md](../../analytics/README.md)、[muse_handoff/BRIEF_v3.md](../../muse_handoff/BRIEF_v3.md)（v3.7，PR #101）、[muse_handoff/drive/README_FOR_MUSE.md](../../muse_handoff/drive/README_FOR_MUSE.md)、[muse_handoff/drive_sync.py](../../muse_handoff/drive_sync.py)（含 PR #100 `new-verify` 与 PR #102 全国州校验）：

- **队列载体**：共享 Google Drive 目录（`outbox/WP-xxxx/`、`returns/WP-xxxx/`、`feedback/WP-xxxx.md`、`status.csv`）。当前云端 Actions 服务账号仅有 `drive.readonly` 权限（见 [docs/plans/crawler_visit_facts_plan.md](crawler_visit_facts_plan.md) §1.2 与 [docs/plans/muse_shadow_runbook.md](muse_shadow_runbook.md)），写 `outbox/` 与 `publish` 仍在本地经人工审阅 `TASK.md` 后执行。
- **两套现有回流契约（关键差异）**：
  1. **目录教会（`church_id`，整数主键）**：通过 `drive_sync.py new-verify --rows <CSV>` 生成 `verify_input.csv`（列：`church_id, handling, name, city, state, known_street, known_website, directory_denomination, website_reading, why`）+ `manifest.csv` + `TASK.md`。Muse 返回 `results.csv`（[muse_handoff/results_TEMPLATE_v3.csv](../../muse_handoff/results_TEMPLATE_v3.csv)，40 列），经 `validate_returns.py --redo --manifest` 校验 → `recheck_sources.py` → `build_seeds.py` → `dbt build` → `mart_publish_churches` → `publish_verified.py`。
     - 注意：`new-verify` 的 `VERIFY_TASK` **已经明确指示** Muse 核查身份：“*If the listed website is another congregation's, say so in `notes` and give the right `official_url`, or leave it blank.*”
     - PR #102 已修复全国范围州校验（按 `manifest.csv` 里的 `state` 校验，不再写死 `CA`）以及 manifest 生效时机（仅当 `results_WPxxxx.csv` 已交付后才并入 `muse_manifest.csv`）。
  2. **Muse 候选（`candidate_ref`，如 `C-001`、`WP0020-015`）**：不在本地 2026-05-08 的 `holyhub.db` 目录快照中。回流走 `new_candidates.csv`（[muse_handoff/new_candidates_TEMPLATE_v3.csv](../../muse_handoff/new_candidates_TEMPLATE_v3.csv)，43 列），由 `build_seeds.py` 按 `candidate_ref` 后写覆盖前写。现有 `drive_sync.py new-recheck` 仅按 `status = unresolved` 或 `unverified_active` 自动选行，尚无按指定冲突清单派发的功能。
- **现有关键不变量**：
  - `AGENTS.md`：同一地址不能证明是同一教会（共享建筑）；同名不代表同一教会；缺失证据不等于否定；公开日志只能输出计数，严禁输出教会名/电话/摘录/路径/明细。
  - `publish_verified.py` / `mart_publish_churches.sql`：**NULL 绝不清空已有字段**（`never blank fields from null inputs`）；绝不把 Facebook URL 写入 `website`。
  - `int_location_readiness.sql`：`website_verified` 要求 `official_url is not null and coalesce(url_evidence, 'name_only') <> 'name_only'`。

---

## 2. 身份冲突分类与 Muse 路由方案

### 2.1 两层判定架构

为了保持 `identity.py` 纯函数、无网络、无数据库依赖，同时覆盖“多教堂碰撞”等语料级冲突，判定分为两层：

1. **单主体页面证据层（`backend/scrapers_v2/identity.py`）**：输入 1 个主体参考记录（`name`, `website`, `address`, `phone`, 可选 `city`/`state`）及其 1..N 个同站范围内（`in_site_scope`）的存档 HTML 页面；输出结构化观测证据（JSON-LD + 普通可见 HTML）、通道匹配结果、证据源类型及 SHA-256 provenance。
2. **语料碰撞与路由分类层（独立纯模块，如 `backend/scrapers_v2/identity_routing.py`）**：结合页面证据层结果 + 调用方传入的轻量语料索引（同域名计数 `site_shared_by`、目录/候选的地址与电话反查索引），将每条记录归入下表 **C0–C7** 中的唯一一类，并给出确定性去向。

### 2.2 冲突分类总表（MECE）

去向枚举严格对应四类动作：**自动接受**、**自动拒绝**、**进 Muse 复核队列**、**丢弃（不拦截/不派活）**。

| 类别代码 | 冲突/判定类别 | 判定条件 | 核心证据字段（私有报告全量；公开 stdout 仅聚合计数） | 去向 | 为什么这样分 |
|---|---|---|---|---|---|
| **C0** | **已匹配（无冲突）** `match` | 站点域名与参考一致且不在排除域列表（非共享大站/非 `.gov`/`.mil`/非目录站/非 FB）；实体绑定成立（单一 `Church` JSON-LD 同名同站，或普通 HTML 满足 `site_is_this_church` 名称/作用域绑定且非多堂点歧义）；**地址或电话至少一个通道为 `True`**，且**另一通道不为 `False`**（`True` 或 `None`）；未命中跨州/跨国强矛盾或跨记录错配。 | `verdict="match"`, `conflict_class="none"`, `allow_extraction=True`, `evidence_source` (`jsonld`\|`plain_html`\|`both`), `address_matches` (`True`\|`None`), `phone_matches` (`True`\|`None`), `matched_signals` (`address_matches`/`phone_matches`), `pages_checked`, `raw_sha256`（多页为有序哈希列表及聚合摘要）, `reference_sha256`, `source_url`, `fetched_at`, `checker_version` | **自动接受**（允许后续提取，**不进 Muse**；仍不得改标为“已核实活跃/聚会地址”） | 计划 §3 PR 2 与 `identity.py` 已确立：确定性通道吻合且无反证即可放行提取，避免把人工预算消耗在无争议站点上。 |
| **C1** | **确定性非本堂站点** `non_congregation_site` | 满足以下任一确定性规则：① `site_shared_by >= 10`（宗派总站/聚合站，如 `jw.org`、`lds.org`）；② 主机名以 `.gov` 或 `.mil` 结尾（PR #98 反例：公园页）；③ 主机名为已知多教会目录站（`churchfinder.com`、`oursweb.net`、`church.org`，brief S5）；④ 参考 `website` 字段本身为 `facebook.com`（违反 `AGENTS.md` 不得入 `website` 规则）。 | `verdict="reject"`, `conflict_class="non_congregation_site"`, `allow_extraction=False`, `reason` (`shared_denomination_site`\|`gov_or_mil_site`\|`directory_host`\|`facebook_in_website`), `site_shared_by`, `reference_host`, `source_url`, `reference_sha256`, `checker_version` | **自动拒绝**（拦截提取，**不进身份冲突复核队列**；若属加州且缺有效官网，可由寻站池另行按计划 §4.3 优先级 1 处理） | 这些域名确定不代表单一堂会，在 #90/#98 已验证零误杀；送进 Muse 身份复核纯属浪费人工时间（每行 8–10 分钟）。 |
| **C2** | **双通道明确矛盾（地址与电话同时对不上）** `two_channel_contradiction` | 在有效作用域页面中提取出**唯一明确**的门牌地址与 10 位电话（JSON-LD 单一实体或普通 HTML 单地址单电话），且参考记录同时具有有效门牌地址与 10 位电话，**两者均明确不符**（`address_matches is False and phone_matches is False`）。 | `verdict="conflict"`, `conflict_class="two_channel_contradiction"`, `allow_extraction=False`, `reason="address_and_phone_contradict"`, `evidence_source`, `address_matches=False`, `phone_matches=False`, `observed_address_count=1`, `observed_phone_count=1`, `raw_sha256`, `reference_sha256`, `source_url`, `fetched_at` | **进 Muse 复核队列**（拦截提取；高优先级；目录教会走 `new-verify` `handling=full`，候选走冲突 recheck） | 计划 §3 PR 2 核心红线：地址和电话双双矛盾，大概率是张冠李戴（挂了另一家教会网站）或已搬迁换号，爬虫无法自行判断是目录错还是网站错，必须由 Muse 用 S1–S3 查证。 |
| **C3** | **跨州/跨国或跨域强矛盾** `cross_state_or_country_mismatch` | 参考记录有合法美国州代码且站内**既未命中本记录城市也未命中本记录街道**，同时：① 站内可识别的全部邮编/地址均落在**其他美国州或加拿大/澳大利亚**（复用 `programs.py` 的 `_US_POSTCODE` / `_AU_POSTCODE` / `_POSTCODE_CA`）；或 ② `source_url` 跨主机重定向到不同域名且页面完全不含本教会特征名称词与地址/电话（排除停放页/无内容页则归 C6）。 | `verdict="conflict"`, `conflict_class="cross_state_or_country_mismatch"`, `allow_extraction=False`, `reason` (`other_state_only`\|`foreign_postcode_only`\|`cross_host_unrelated_redirect`), `expected_state`, `observed_states`, `observed_foreign_postcode`, `redirect_host_mismatch`, `city_match=False`, `street_match=False`, `raw_sha256`, `source_url` | **进 Muse 复核队列**（拦截提取；中优先级；`handling=full`） | 目录里 99.6% 缺门牌号、93.1% 缺电话，单靠 C2 抓不到像 #95 发现的“Nashville 记录挂纽约 `abyssinian.org`”这类明显张冠李戴；用州级邮编（而非城市名，避免邻镇误杀）可高精确补齐 C2 的盲区。 |
| **C4** | **一对多碰撞（对上多个教堂或指向他堂）** `multi_church_collision` | 满足以下任一语料级碰撞：<br>• **C4a（小簇共享同站，`2 <= site_shared_by < 10`）**：2–9 条记录共用同一网站主域且未通过 `in_site_scope` 区分堂点子路径，且页面证据无法唯一绑定到当前记录。<br>• **C4b（错配他堂）**：当前网站提取出的门牌地址或电话与当前记录不符（`False`），但**精确匹配**语料中另一条（或多条）`church_id`/`candidate_ref` 的地址+电话（或同州门牌地址）。 | `verdict="conflict"`, `conflict_class="multi_church_collision"`, `allow_extraction=False`, `collision_kind` (`shared_site_small_cluster`\|`matches_other_subject`), `site_shared_by`, `matched_other_subject_ids`（仅私有文件）, `in_site_scope`, `address_matches`, `phone_matches`, `raw_sha256`, `reference_sha256` | **进 Muse 复核队列**（拦截提取；高优先级；`handling=full`，在私有 `why` 中注明碰撞类型及关联 ID 供 Muse 依据 D4/D5 判断重复、多堂点或共用建筑） | 真实成因只能是三种之一：多堂点共享主站、数据库重复记录、或两间会众共用一栋楼。`AGENTS.md` 禁止仅凭同址/同站自动合并或任选其一，必须交 Muse 确定 `duplicate_of_church_id`、`meets_in_building_of` 或正确堂点页。 |
| **C5** | **站内证据自相矛盾 / 单通道冲突** `mixed_or_self_contradictory` | 细分为三类子场景：<br>• **C5a（单通道不符）**：仅地址不符或仅电话不符（如 `address=False, phone=True/None`，或 `phone=False, address=True/None`）。<br>• **C5b（页内多地址/多堂点歧义）**：单页或多页提取出 `>= 2` 个不同门牌地址（或 `>= 2` 个 `Church` JSON-LD 实体），且 `in_site_scope` 未限定到单一堂点，无法唯一归属。<br>• **C5c（名实矛盾）**：页面实体名/标题明显指向另一堂会名称，但地址或电话却命中当前记录（常见于借堂/合并/更名）。 | `verdict`：C5a 维持 `"no_comparable"`（`allow_extraction=True`）；C5b/C5c 见开放问题 **Q1**（建议 C5b 仅在同时无本堂地址命中或命中 C4 时入 Muse，C5c 视同借堂/更名线索）；字段包含 `conflict_class` (`single_channel_mismatch`\|`multi_campus_ambiguous`\|`name_mismatch_contact_match`), `address_matches`, `phone_matches`, `observed_address_count`, `observed_phone_count`, `name_match`, `campus_signals`, `raw_sha256` | **C5a：丢弃出强冲突队列（暂不拦截提取，也不派 Muse）**，仅在私有报告中单列计数以监控误杀；<br>**C5b（无本堂匹配的多堂点）/ C5c：进 Muse 复核队列**（详见 **Q1**） | `test_identity.py` 已将“办公室地址不同”和“第二办公电话不同”定为必须放行的反例；若把 C5a 派给 Muse 会迅速爆仓。而 C5b/C5c 涉及多堂点/更名/借堂，正对应计划 §4.1 第 4 条“身份难题”，需按本堂匹配情况精细分流。 |
| **C6** | **无可比证据（字段缺失或页面无结构化/文本联系方式）** `no_comparable` | 满足以下任一：① 参考记录缺完整门牌地址和有效 10 位电话；② 页面未检出可规范化的门牌地址或 10 位电话（含纯图片/JS 渲染空页）；③ HTML 无法解码或 JSON-LD 损坏且普通 HTML 亦无可比证据；④ 重定向到无法判断的停放/错误页。 | `verdict="no_comparable"`, `conflict_class="none"`, `allow_extraction=True`, `reason` (`missing_reference_fields`\|`no_page_contact_evidence`\|`unreadable_html`\|`malformed_jsonld_no_html_fallback`), `address_matches=None`, `phone_matches=None`, `evidence_source="none"`, `raw_sha256` | **丢弃出身份冲突队列（不派 Muse 身份复核）**；允许提取并标为“身份未核实”（`identity_unconfirmed`）。若属 JS 渲染/抓取被挡，改由爬虫抓取状态走计划 §4.3 优先级 2（`js_rendered`/`blocked` 池），不混入身份冲突池。 | 计划 §3 PR 2 明确修订“没得比的不挡”。目录里绝大部分记录缺门牌与电话，证据缺失按 `AGENTS.md` 必须保持未知，既不能判为冲突，也不能塞进人工队列。 |
| **C7** | **未存档或非法输入（非身份判定）** `unarchived_or_invalid` | 主体尚未拥有 HTTP 200 且非空 `r2_key` 的本地/R2 存档 HTML（例如尚未发布、从未抓取过的 Muse 候选）；或输入行缺 provenance / 重复 `subject_id`。 | 报告聚合层：`skipped_no_archive` 计数（与 `evaluated` 分列）；非法 manifest 行：CLI 直接非零退出、不写半成品文件（保持 `check_website_identity.py` 现有契约） | **丢弃（不产生身份 verdict，不进 Muse）**；在 2,543 候选报告中显式报告覆盖分母（`archived` vs `unarchived`） | 遵守 `AGENTS.md`“不混淆单位、记录分子分母与排除项”与“缺失输入视为未验证而非通过”。 |

### 2.3 进入 Muse 复核队列后的优先级与派活映射

- **优先级排序（派给 Muse 时）**：
  1. **P1**：`C2`（双通道矛盾）+ `C4b`（精确命中他堂记录）—— 误导访客风险最高、命中精准度最高。
  2. **P2**：`C3`（跨州/跨国强矛盾）+ `C4a`（小簇共享同站无法消歧）。
  3. **P3**：`C5b`/`C5c`（经 Q1 批准后入队的多堂点/更名/借堂难题）。
- **每批上限与防重复派发**：遵循计划 §4.3，单包建议 ≤ 50 条；派发前必须过滤掉已在 `status.csv` 中处于 `queued`/`started`/`needs_fix`/`pending_build` 的同一主体，以及在最近 N 天（建议 90 天）内已由 `results_WP*.csv` 或冲突 recheck 解决且 `reference_sha256` + `raw_sha256` 未变化的主体。
- **隐私红线（D-H）**：公开 CI 日志、stdout、stderr、PR 评论只能输出聚合计数（`subjects`, `match`, `conflict`, `reject`, `no_comparable`, `unarchived` 及各 `conflict_class` 计数）；`subject_id` 列表、URL、碰撞目标 ID、电话/地址差异明细只写进权限 `0600` 的本地私有目录或 R2 `analytics_private/v1/`（须先确认 bucket 私有设置）。

---

## 3. 与现有 Muse 流程的冲突 & 需要业主决定的问题

以下 7 个问题涉及与现有代码/不变量的冲突或产品规则取舍，**需业主拍板后再激活对应行为**（其中 Q1–Q5 影响任务卡边界，每项均给出推荐默认值以便先行推进无争议部分）：

### Q1：单通道矛盾（C5a）与多堂点歧义（C5b）是否拦截提取并派给 Muse？
- **冲突点**：PR #109（`identity.py` + `test_identity.py`）规定单通道矛盾与多堂点均返回 `no_comparable` 且 `allow_extraction=True`；但计划 §3（第 229 行）规定“多堂点绑定不了的不显示”，§4.1 将多堂点与来源冲突列为 Muse 身份难题。
- **选项**：
  - **A**：仅 C2/C3/C4 拦截并派 Muse；C5a/C5b 全部沿用 `no_comparable` 且不派 Muse。
  - **B（推荐）**：C5a（仅地址或仅电话单通道不符）**不拦截提取、不自动派 Muse**（保留 PR #109 全部反例测试，仅在私有报告单列 `single_channel_mismatch` 供抽样观察）；C5b（多堂点页面且 `in_site_scope` 无法限定单堂路径）在未命中本堂门牌地址时标记 `needs_campus_binding=True`，仅当**同时命中 C4（多记录共享站）或站内任何地址均不匹配本堂**时派 Muse。
  - **C**：凡 C5a/C5b 一律拦截提取并派 Muse。
- **建议**：选 **B**。既保住 PR #109 的防误杀基线（办公室地址/第二电话不挡），又精准捕获多堂点错配，不会把 Muse 队列撑爆。

### Q2：2,543 个 Muse 候选（`candidate_ref`）中的身份冲突走哪条 Muse 派活通道？
- **冲突点**：`drive_sync.py new-verify`（PR #100/#102）仅支持目录 `church_id` 且硬编码查 2026-05-08 的 `holyhub.db` 快照；2,543 候选的主键是 `candidate_ref`，不在 `holyhub.db` 中。现有 `new-recheck` 虽按 `candidate_ref` 回流，但只支持 `unresolved` / `unverified_active`。
- **选项**：
  - **A（推荐）**：分主体复用现有两条回流契约——目录教会（`church_id`）走 `drive_sync.py new-verify`（补充 `--reference-csv` 选项摆脱对过时 `holyhub.db` 的硬依赖），回流 `results.csv`；候选教会（`candidate_ref`）走 `drive_sync.py new-recheck --conflict-rows <CSV>`，回流 `new_candidates.csv`，复用 `check_recheck`、`validate_returns.py` 与 `build_seeds.py` 既有覆盖逻辑。
  - **B**：新建独立的冲突复核模板 CSV、校验器、seed 表和 dbt 模型。
  - **C**：仅把目录教会（`church_id`）转给 Muse，2,543 候选只出报告不派活。
- **建议**：选 **A**。零新增 Muse CSV 模板，不改变 `validate_returns.py` / dbt 主干契约，实施与人工学习成本最低。

### Q3：当 Muse 确认目录里登记的 `website` 属于“另一家教会”，且本教会没有官网时，如何清理生产库里错误的 `website`？
- **冲突点**：`drive_sync.py:455` 要求 Muse 遇到错站且无新官网时留空 `official_url` 并在 `notes` 说明；但 `AGENTS.md`、`mart_publish_churches.sql:3` 和 `scripts/publish_verified.py:101-102` 明确禁止“NULL 输入清空已有字段”。若不解决，生产库的错误 `website` 会永久残留，访客仍会点到别人教会的网站，爬虫也会反复抓取。
- **选项**：
  - **A（推荐）**：保持 `publish_verified.py`“NULL 绝不清空”不变量不变；短期内，爬虫侧通过冲突状态拦截提取，同时由离线脚本从 Muse 核实结果生成**显式“清除错误 website”待审计划**（类似 #94/#96 `scripts/restore_denomination.py` 的 dry-run + `publish_log` 可回滚模式，绝不走自动发布 8 条件，必须业主逐批审批）；中期再评估是否在 `fact_holds.csv` 增设 `website` 抑制项。
  - **B**：修改 `results_TEMPLATE_v3.csv` 增加结构化列 `listed_website_status`，并修改 `publish_verified.py` 支持显式置空 `website`。
  - **C**：不清生产库 `website`，仅阻止爬虫提取。
- **建议**：选 **A**。既守住核心发布安全不变量，又避免 C 方案让用户继续点击错误链接，且复用了项目里已经成熟的审阅清空模式。

### Q4：普通 HTML 证据模块（`identity.py`）与 `programs.py` 的 `site_is_this_church` 如何分工？
- **冲突点**：两者都需要从原始 HTML 提可见文本、判断站点归属与异州邮编；若各自维护两套正则易漂移，但直接替换会破坏 `programs.py` 已在三次 200 样本抽样（#90/#95/#98）中验证的 fail-closed 口径。
- **选项**：
  - **A（推荐）**：两者职责保持分离（`identity.py` 管离线冲突检测与 Muse 路由，`site_is_this_church` 管儿童项目展示 fail-closed），将纯文本清洗与邮编/街道规范化抽成无副作用的共享纯函数（或保持一致并加交叉回归测试）；本次 #103 **不修改** `programs.py` 的生产判定行为。
  - **B**：用 `identity.py` 取代 `site_is_this_church`。
  - **C**：把 `identity.py` 合并进 `programs.py`。
- **建议**：选 **A**。零回归风险，且保证 `identity.py` 可离线运行、不依赖 `httpx`/LLM/数据库。

### Q5：2,543 个候选私有报告的 HTML 存档从哪来？未入 R2 的候选怎么处理？
- **冲突点**：2,543 个候选来自 gitignored 的 `muse_candidates.csv`。只有已发布到生产库并经过 `fetch` 的子集在 R2 `raw_html/{church_id}/...` 有存档；其余未发布候选既无 `church_id` 也无 R2 存档（`recheck_sources.py` 默认不持久化原始 HTML）。此外，编码 agent 在干净 checkout / CI 中无法访问私有 CSV 和 R2 凭据（计划 §7）。
- **选项**：
  - **A（推荐）**：分两步、诚实口径。代码任务卡交付离线清单构建 + 报告聚合脚本（支持本地 HTML 目录及可选只读 R2 导出索引），**严禁发起实时网络请求**；无存档的候选显式计入 `unarchived`（C7）。业主在私有环境先对**已有存档子集**跑出真实报告（明确列出 `archived / 2543` 覆盖率）；如需覆盖剩余未存档候选，由业主单独批准一次礼貌、遵守 robots.txt 的本地私有归档抓取，或待发布后随常规 `fetch` 补齐。
  - **B**：在报告脚本中直接对 2,543 个 URL 发起实时 HTTP 抓取。
  - **C**：冻结报告，直到全部 2,543 个候选发布上线并完成一轮全量抓取。
- **建议**：选 **A**。B 违反 `identity.py` 零网络契约与 `AGENTS.md` 不擅自扩范围抓站的规则；C 会不必要地长期阻塞对普通 HTML 规则准确率的实测检验。

### Q6：冲突包是否自动 `publish` 到 Google Drive？
- **冲突点**：云端服务账号目前仅有 `drive.readonly`；且新规则首轮上线前未经真实样本校准，自动派活可能向 Muse 推送大量误报。
- **选项**：
  - **A（推荐）**：路由脚本默认 **dry-run / 本地生成 `outbox/WP-xxxx/` 预检包**，不自动调用 `publish`，由业主核对计数、抽查私有冲突样本后手动 `drive_sync.py publish WP-xxxx`。
  - **B**：自动 `publish` 到 Drive。
- **建议**：选 **A**。与当前权限一致，也与计划 §4.3 渐进上线策略吻合。

### Q7：本次 #103 是否把 `identity.py` 接入线上 `extract.py`（`website_v3`）？
- **冲突点**：`extract.py` 中将 artifact 标为 `skipped`/`error` 不可逆（见 `extract.py` 头注释）；且接入生产提取需要新的 DB 状态/迁移，并应在 2,543 候选私有报告完成误差抽检后再接线。
- **选项**：
  - **A（推荐）**：本次 #103 保持纯离线 + 报告 + Muse 派活适配器，**不改 `extract.py` 与 `migrations/`**；待私有报告和抽样复核通过后，另开独立 PR 接入运行态提取门禁。
  - **B**：在 #103 内同步接入 `extract.py` 并新增数据库迁移。
- **建议**：选 **A**。低风险、符合“先离线评估、后上线拦截”的工程原则。

---

## 4. 剩余工作拆分：4 张独立可合并任务卡

### 4.1 依赖顺序与合并路线

```mermaid
flowchart LR
    C1["卡 1: agent/103-plain-html-evidence<br/>普通 HTML 证据 + 多页比对"] --> C2["卡 2: agent/103-conflict-classifier<br/>C0-C7 冲突分类 + 多教堂碰撞"]
    C2 --> C3["卡 3: agent/103-muse-conflict-routing<br/>对接 Muse drive_sync 派活"]
    C2 --> C4["卡 4: agent/103-candidate-private-report<br/>2,543 候选私有清单与离线报告"]
    C3 -. "软依赖（若直接生成 WP 包）" .-> C4
```

- **推荐合并顺序**：**卡 1 → 卡 2 → 卡 3 & 卡 4**（卡 3 与卡 4 在卡 2 合并后可并行开发；若卡 4 的文档/CLI 需引用卡 3 的 `--conflict-rows` 参数，则卡 3 先合入）。
- **共用 PR 契约（所有任务卡适用）**：
  - **分支命名**：严格使用 `agent/103-<短描述>`，基于最新 `main` 切出。
  - **PR 标题**：中文或英文简明描述，末尾带 `(#103)`。
  - **PR 正文首行**：固定写 `Refs #103`（在全部任务卡完成并经业主确认前，**不要写 `Closes #103`**）。
  - **PR 正文必备章节**：
    1. `## What changed`（改动文件与行为）
    2. `## Hypothesis & check`（预期改善 + 可证伪检查）
    3. `## Verification`（实际执行的命令、Python 版本、通过/失败/跳过数及跳过原因）
    4. `## Privacy & safety`（确认无网络调用、无生产写、stdout/stderr 无私有字段泄漏）
    5. `## Not done / Limits`（明确未覆盖范围）
  - **CI / Auto-merge 注意**：触及 `backend/scrapers_v2/**`、`scripts/**`、`muse_handoff/**` 会命中 [.github/automerge-policy.yml](../../.github/automerge-policy.yml) 的 `prod_write_or_spend` 规则，自动标为 `needs-review` 等待人工审阅，属预期行为；**严禁**修改 `.github/` 任何文件。

---

### 任务卡 1：普通 HTML 页面身份证据与多页比对

- **分支名**：`agent/103-plain-html-evidence`
- **依赖**：无（基于 `main` `d121753`）
- **目标**：扩展 [backend/scrapers_v2/identity.py](../../backend/scrapers_v2/identity.py)（升级 `VERSION` 至 `"identity.v2"`），在完整保留 `identity.v1` JSON-LD 行为与全部现有测试的前提下，新增：
  1. **普通可见 HTML 的地址、电话与异州/异国邮编提取**（覆盖页脚、`<address>`、`tel:` 链接与联系/到访页，不依赖 `trafilatura`）；
  2. **多页输入入口 `check_identity_pages(pages, reference)`**（单页 `check_identity(...)` 保持完全向后兼容，可委托给多页入口），支持按 `in_site_scope` 过滤非本堂子路径并汇总多页观测信号与有序 `raw_sha256` 列表。
- **输入文件（必读）**：
  - [backend/scrapers_v2/identity.py](../../backend/scrapers_v2/identity.py)
  - [tests/scrapers_v2/test_identity.py](../../tests/scrapers_v2/test_identity.py)
  - [scripts/check_website_identity.py](../../scripts/check_website_identity.py)
  - [backend/scrapers_v2/programs.py](../../backend/scrapers_v2/programs.py)（重点读 `page_text`、`_NOT_XML`、`_US_POSTCODE`、`_AU_POSTCODE`、`_POSTCODE_CA`、`in_site_scope`、`_identity_words`、`_COMMON_NAME_WORDS`）
  - [muse_handoff/validate_returns.py](../../muse_handoff/validate_returns.py)（重点读 `street_tokens`、`street_key`、`STREET_SUFFIX`、`STREET_DIRECTION`、`UNIT_WORDS`）
- **核心设计规格**：
  - 文本提取使用 `lxml.html`（项目已有依赖）提取全部可见文本（保留页脚/导航，剔除 `script`/`style`/`noscript`/`template`/`svg`/`head`/`iframe`，先清洗 `_NOT_XML` 控制字符），同时解析 `<a href="tel:...">` 中的电话号码。
  - **优先级与防误判**：
    - 若存在单一、同名同站的 `Church` JSON-LD 实体，沿用 JSON-LD 通道并记 `evidence_source="jsonld"`（若普通 HTML 也给出额外确认可记 `"both"`，但不得用模糊 HTML 覆盖明确 JSON-LD）。
    - 若无可用 `Church` JSON-LD（缺失、为通用 `Organization`、或解析失败），回退到普通 HTML 提取：
      - 实体名称/作用域绑定：页面文本或域名必须满足名称绑定（单字/常见名如 `"Grace"` / `"Mount Zion"` 需额外有城市或街道词辅助；与 `programs.py` 逻辑对齐），否则不把页面联系方式当作该教会的直接证据（但仍记录跨州/跨国邮编用于 C3 判定）。
      - 地址提取：识别带门牌号的街道 + 城市 + 州（含邮编）模式，规范化口径与 `street_key` 对齐（保留方向 `E`/`W`、保留门牌号整数边界避免 `23` 命中 `123`、规范后缀 `St`/`Ave`/`Blvd`/`Rd`/`Dr`/`Ln`/`Ct`/`Way`/`Pl`/`Hwy`/`Pkwy`、忽略 `Suite`/`Unit`/`#` 后缀对比或严格对比需在 docstring 写明）。
      - 电话提取：仅提取合法 10 位北美电话（支持 `+1`、括号、连字符、点号、`tel:`），排除日期/年份/邮编/非 10 位数字。
      - 唯一性规则：若普通 HTML 汇总后发现 `>= 2` 个不同规范化门牌地址（多堂点页），不得随意挑第一个匹配，须记 `observed_address_count >= 2` 并保持非阻塞 `no_comparable`（原因 `multi_address_ambiguous`）且不伪装成单地址冲突。
  - `IdentityResult` 新增只读字段（向后兼容旧字段名与 `allow_extraction`）：`evidence_source`（`"jsonld"` | `"plain_html"` | `"both"` | `"none"`）、`observed_address_count: int`、`observed_phone_count: int`、`observed_states: tuple[str, ...]`、`observed_foreign_postcode: bool`、`name_bound: bool`。所有新字段均**不得包含原始电话、地址或名称明文**。
  - 同步更新 `scripts/check_website_identity.py`：除原有单页 `html_path`/`source_url`/`fetched_at` 外，可选支持单条 subject 传 `pages: [{html_path, source_url, fetched_at}, ...]`（仍禁止重复 `subject_id`）。
- **完成标准（含验证命令与期望结果）**：
  1. 全部既有 21 个合成测试保持通过（无修改断言以迁就新逻辑）：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity.py`
     - 期望：全部原有测试 + 新增测试 `passed`，`0 failed`，`0 skipped`。
  2. 覆盖普通 HTML 核心正反例（页脚地址+`tel:` 电话匹配、双通道普通 HTML 矛盾触发 `conflict`、仅地址或仅电话矛盾不触发 `conflict`、多地址/多堂点页 abstention、跨州/加拿大/澳洲邮编检出、`23 Main` ≠ `123 Main`、`E Main` ≠ `W Main`、含 `\x00`/`\x0c` 控制字符的 HTML 不崩溃、无明文隐私出现在 `report()` 中）：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity.py -v`
     - 期望：至少新增 ≥ 12 个独立合成测试全部 `PASSED`。
  3. CLI 单页与多页 manifest 均只向 stdout 输出聚合计数，错误时不回显路径/电话/名称：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity.py -k "manifest or pages or private"`
     - 期望：全部 `PASSED`。
  4. 语法与空白检查干净，且 `programs.py` 相关测试不受影响：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_programs.py && git diff --check`
     - 期望：`test_programs.py` 全绿，`git diff --check` 无输出（退出码 0）。
- **约束**：
  - 不新增任何第三方依赖（仅使用 Python 3.11 stdlib 与项目已装的 `lxml`）。
  - 零网络调用、零数据库读写、零 LLM 调用。
  - 保持 `check_identity(raw_html, reference, *, source_url, fetched_at)` 签名与返回对象的旧属性完全向后兼容。
- **不做什么**：
  - 不修改 `backend/scrapers_v2/programs.py` 的生产规则和 `CHECKS_VERSION`。
  - 不修改 `backend/scrapers_v2/extract.py`、`fetch.py` 或任何 SQL migration。
  - 不实现跨教堂碰撞检测或 Muse 派活（属于卡 2、卡 3）。
- **已知坑**：
  - `trafilatura` 会剥离页眉页脚，而 68%+ 教会地址与电话就在页脚——**必须**用 `lxml.html` 可见文本，不能用 `trafilatura`。
  - 页面中常有 XML 禁止的控制字符（`\x00-\x08\x0b\x0c\x0e-\x1f`），直接喂给 `lxml` 会抛错（PR #88 坑）；必须先替换为空格。
  - 年份（如 `VBS 2026`）、时间（如 `10:00 AM`）、ZIP+4 容易被宽松正则误判为门牌号或电话；必须坚持严格模式与边界锚定。
  - 确认本地 Python 为 3.11+（`python3 --version`）；若仓库旧 `venv/` 是 3.10 不要用它跑测试。
- **PR 格式**：分支 `agent/103-plain-html-evidence`，标题 `Add plain-HTML and multi-page evidence to offline website identity checker (#103)`，首行 `Refs #103`。

---

### 任务卡 2：身份冲突分类器（C0–C7）与多教堂碰撞检测

- **分支名**：`agent/103-conflict-classifier`
- **依赖**：**卡 1**（`agent/103-plain-html-evidence`）
- **前置业主确认**：**Q1**（若尚未拍板，按推荐方案 **B** 实现并通过参数显式化，后续可单行切换）。
- **目标**：新增纯离线模块 `backend/scrapers_v2/identity_routing.py`（及对应测试 `tests/scrapers_v2/test_identity_routing.py`），在单主体 `IdentityResult` 之上叠加上下文碰撞检测与 **C0–C7** 确定性分类，产出每条记录的 `conflict_class`、`disposition`（`auto_accept` | `auto_reject` | `muse_review` | `discard`）、`muse_priority`（`P1` | `P2` | `P3` | `None`）及去隐私的安全摘要计数。
- **输入文件（必读）**：
  - 本文第 2 节（C0–C7 判定条件与去向表）
  - [backend/scrapers_v2/identity.py](../../backend/scrapers_v2/identity.py)（卡 1 合并后的版本）
  - [backend/scrapers_v2/programs.py](../../backend/scrapers_v2/programs.py)（`SHARED_SITE_LIMIT = 10`、`.gov`/`.mil`、`in_site_scope`）
  - [muse_handoff/validate_returns.py](../../muse_handoff/validate_returns.py)（`DIRECTORY_HOSTS`、`is_fb`）
  - [scripts/check_website_identity.py](../../scripts/check_website_identity.py)
- **核心设计规格**：
  - 提供纯函数入口：
    - `build_corpus_index(references: Iterable[dict]) -> CorpusIndex`：基于离线参考列表计算每个规范化主机名的共享计数 `site_shared_by`、每个规范化门牌地址 `(street, city, state)` 与 10 位电话对应的 `subject_id` 集合（不碰任何 DB）。
    - `classify_identity(subject_id: str, subject_type: str, result: IdentityResult, reference: dict, corpus: CorpusIndex | None = None) -> RoutingDecision`：严格按 **C1 → C2 → C4b → C3 → C4a → C5 → C0 → C6** 的确定性优先级判定（确保 C1 非本堂站点先于 C2/C3 拦截，C4b 错配他堂优先于普通 C5）。
    - `RoutingDecision.public_summary(decisions)`：仅返回聚合字典（总主体数、按 `disposition` 计数、按 `conflict_class` 计数、按 `muse_priority` 计数），绝不包含 `subject_id`、名称、电话、地址、URL。
    - `RoutingDecision.private_record()`：含 `subject_id`、`subject_type`（`"church"` | `"candidate"`）、`conflict_class`、`disposition`、`muse_priority`、`allow_extraction`、`reason`、`collision_kind`、`matched_other_subject_ids`、`raw_sha256`、`reference_sha256`、`source_url`、`fetched_at`、`checker_version`，仍不复制明文个人电话。
  - 在 `scripts/check_website_identity.py` 增加可选参数 `--routing-output <PRIVATE.jsonl>`（同样使用 `open("x")` 防覆盖，权限 `0600`），仅向 stdout 增加聚合分类计数；不传该参数时行为与旧 CLI 100% 兼容。
- **完成标准（含验证命令与期望结果）**：
  1. 覆盖全部 C0–C7（含 C4a/C4b、C5a/C5b/C5c）的独立合成反例测试全部通过：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity_routing.py -v`
     - 期望：覆盖 C0、C1（4 种子因）、C2、C3（异州/加/澳/无关跨域重定向）、C4a、C4b、C5a（不拦截且不派 Muse）、C5b（多堂点有/无本堂匹配）、C5c、C6 及优先级覆盖用例，全部 `PASSED`。
  2. 防泄漏测试：验证 `public_summary` 与 CLI stdout/stderr 均不出现任何 `subject_id`、教会名、电话、地址、URL 或输出路径：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity_routing.py -k "leak or privacy or public_summary"`
     - 期望：全部 `PASSED`。
  3. 原有身份测试不回归：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity.py tests/scrapers_v2/test_identity_routing.py && git diff --check`
     - 期望：全部 `PASSED`，`git diff --check` 无输出。
- **约束**：
  - 纯离线、零网络、零数据库依赖、不新增 pip 包。
  - 严禁把 `C4a`/`C4b` 自动合并为重复教会（遵循 `AGENTS.md`：共享地址/站点不等于同一教会，只能送 Muse 复核）。
  - 私有文件写入前用 `os.open(..., os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)` 保证不覆盖且权限为 `0600`。
- **不做什么**：
  - 不修改 `muse_handoff/drive_sync.py`、`validate_returns.py`、`build_seeds.py` 或 dbt 模型（属于卡 3）。
  - 不连接生产数据库或 R2。
- **已知坑**：
  - `site_shared_by` 统计时需对 URL 规范化主机名（去 `www.`、小写），但对于像 `crosschurch.com/chapel-on-the-creeks/` 这类**带堂点特征子路径**的共享域，若 `in_site_scope` 已将其限定到单堂点路径且该路径内地址/电话匹配，不应误判为 C4a 冲突！
  - C4b 反查“命中他堂”时必须排除当前 `subject_id` 本身，且不能用缺失地址（无门牌号）或空电话做碰撞键。
  - 公共机构地址（如两家教会共享同一街道门牌，即 host+guest）会导致 C4b 命中同址另一教会；仅在**当前记录的地址或电话与站点不符**的前提下才触发 C4b，若当前记录本身地址匹配则走 C0（或 C5a），避免把正常共享建筑误报为跨记录错配！
- **PR 格式**：分支 `agent/103-conflict-classifier`，标题 `Add identity conflict taxonomy (C0-C7) and multi-church collision classifier (#103)`，首行 `Refs #103`。

---

### 任务卡 3：身份冲突转给 Muse 派活适配器

- **分支名**：`agent/103-muse-conflict-routing`
- **依赖**：**卡 2**（`agent/103-conflict-classifier`）
- **前置业主确认**：**Q2**（双通道复用方案 A）、**Q6**（默认只生成本地 outbox 预检包，不自动 `publish`）。
- **目标**：把卡 2 产出的 `disposition == "muse_review"` 私有记录转换为 Muse 可直接执行、且回流时能通过现有 `validate_returns.py` 与 `build_seeds.py` 的工作包，包括：
  1. 在 [muse_handoff/drive_sync.py](../../muse_handoff/drive_sync.py) 中：
     - 扩展 `new-verify` 支持可选 `--reference-csv <FILE>`（在 `holyhub.db` 之外或替代 `holyhub.db` 提供最新目录字段，解决 2026-05-08 快照过时问题，向后兼容原有 `--db` 行为）；
     - 扩展 `new-recheck` 支持 `--conflict-rows <FILE>`（按指定 `candidate_ref` 冲突列表生成 `recheck_input.csv` + `identity_conflict` 原因列与专用 `TASK.md` 段落，回流 `new_candidates.csv` 并完全兼容现有 `check_recheck`）。
  2. 新增离线转换脚本 `scripts/route_identity_conflicts_to_muse.py`：读取卡 2 的私有路由 JSONL，按优先级（P1 → P2 → P3）、单包上限（默认 `--batch-size 50`）和去重规则（跳过 `status.csv` 中未完成包或近期已复核且指纹未变的主体），拆分成目录教会 CSV 与候选教会 CSV，并可选 `--build-packages` 调用 `drive_sync.py` 在本地 `outbox/WP-xxxx/` 生成预检包（**绝不自动 `publish`**）。
- **输入文件（必读）**：
  - [muse_handoff/drive_sync.py](../../muse_handoff/drive_sync.py)（特别是 `cmd_new_verify`、`verify_rows`、`cmd_new_recheck`、`recheck_rows`、`check_recheck`、`pull_package`）
  - [muse_handoff/validate_returns.py](../../muse_handoff/validate_returns.py)
  - [analytics/scripts/build_seeds.py](../../analytics/scripts/build_seeds.py)（特别是 `build_manifest`、`build_results`、`build_candidates`）
  - [tests/test_drive_sync.py](../../tests/test_drive_sync.py)
  - [tests/test_validate_results_state.py](../../tests/test_validate_results_state.py)
  - `backend/scrapers_v2/identity_routing.py`（卡 2 产出）
- **核心设计规格**：
  - **严格遵循隐私与非偏见原则**：
    - `verify_input.csv` 的 `why` 列和候选 `identity_conflict` 列只写冲突类别代码与客观触发信号（如 `C2: address_and_phone_contradict`、`C4b: matches_other_subject`），**不把爬虫抽取或数据库值写成既定事实**（沿用 PR #100 `VERIFY_TASK` 的原则：“*Neither is evidence*”）。
    - `route_identity_conflicts_to_muse.py` 的 stdout 只输出聚合计数 JSON（`total_conflicts`, `skipped_already_queued`, `skipped_recently_verified`, `church_rows`, `candidate_rows`, `packages_created`），所有私有明细仅写入 `--out-dir` 下的 `0600` 文件。
  - **去重状态文件（幂等防重复派活）**：支持传入 `--outbox-dir`（扫描未 `ingested` 包中的 `verify_input.csv`/`recheck_input.csv`）与可选 `--history-jsonl`（记录已派发的 `(subject_id, raw_sha256, reference_sha256)`），同一指纹不重复派发；若网站内容或参考记录变了（指纹变化）则允许重新入队。
  - **回流闭环验证**：验证生成的目录包在模拟 Muse 交付 `results.csv` 后能完整通过 `drive_sync.pull_package(..., recheck=False)` 与 `validate_returns.py`；验证生成的候选冲突包在模拟 Muse 交付 `new_candidates.csv` 后能通过 `check_recheck` 与 `validate_returns.py`。
- **完成标准（含验证命令与期望结果）**：
  1. 新增 `tests/test_identity_muse_routing.py` 覆盖：① 目录教会与候选教会分流、P1→P2→P3 排序、单包上限分片；② `new-verify --reference-csv` 脱离 `holyhub.db` 生成合法 `verify_input.csv` + `manifest.csv` + `TASK.md`；③ `new-recheck --conflict-rows` 生成候选冲突包并通过 `check_recheck` 往返测试；④ 已在队列或指纹未变记录跳过、指纹变化重新入队；⑤ stdout/stderr 零私有信息泄漏；⑥ 默认绝不调用 `cmd_publish` 或写 `DRIVE`。
     - 命令：`python3 -m pytest -q tests/test_identity_muse_routing.py -v`
     - 期望：全部 `PASSED`。
  2. 既有 `drive_sync` 与全国州校验测试全绿：
     - 命令：`python3 -m pytest -q tests/test_drive_sync.py tests/test_validate_results_state.py tests/test_build_seeds.py && git diff --check`
     - 期望：全部 `PASSED`，`git diff --check` 无输出。
- **约束**：
  - 不修改 `results_TEMPLATE_v3.csv`、`new_candidates_TEMPLATE_v3.csv` 列定义，不破坏现有 dbt 模型或 `publish_verified.py`。
  - 绝不调用 Google Drive 写操作、不自动运行 `publish`、不读写真实 `CHURCHMAP_DRIVE`。
  - `new-verify` 保持对旧 CLI 参数 `--db` 的完全兼容。
- **不做什么**：
  - 不实现“自动清空生产库错误 `website`”（见 Q3，需单独审批）。
  - 不接入 GitHub Actions 定时派活（当前服务账号无 Drive 写权限）。
  - 不改动 `BRIEF_v3.md` 的核心研究规则（仅在生成包的 `TASK.md` 中说明冲突原因）。
- **已知坑**：
  - `csv.DictReader` 遇到短行时会返回 `None` 而非 `""`（`drive_sync.py:805` 注释过此坑），读取字段必须用 `(r.get(k) or "").strip()`。
  - `build_seeds.py:build_manifest()` 依赖 `outbox/WP-xxxx/manifest.csv` 且仅在 `returns/results_WPxxxx.csv` 存在时才并入 `muse_manifest.csv`（PR #102）；生成的 `manifest.csv` 必须严格符合 `MANIFEST_COLS` 且位于 `outbox/WP-xxxx/manifest.csv`。
  - `validate_returns.py` 对 `results.csv` 的州校验依赖 `manifest.csv` 的 `state` 列；`--reference-csv` 必须保留合法两位州代码（或显式空值用于加拿大记录）。
  - 千万不要用真实 `muse_handoff/outbox/` 跑测试，全部使用 `pytest` `tmp_path` + `monkeypatch`。
- **PR 格式**：分支 `agent/103-muse-conflict-routing`，标题 `Route website identity conflicts to Muse via drive_sync verification/recheck packages (#103)`，首行 `Refs #103`。

---

### 任务卡 4：2,543 个候选的私有清单构建与离线评估报告脚本

- **分支名**：`agent/103-candidate-private-report`
- **依赖**：**卡 1** + **卡 2**（强依赖）；**卡 3**（软依赖，若报告一步联动生成待派 CSV/预检摘要则需等卡 3 合入）
- **前置业主确认**：**Q5**（离线诚实分母口径，不在报告脚本里发起实时网络抓取）。
- **目标**：提供可复现、隐私安全的离线工具 `scripts/build_candidate_identity_report.py`（及单元测试 `tests/scrapers_v2/test_candidate_identity_report.py`）和简短私有运行说明，使业主在持有私有文件（`muse_candidates.csv` + 本地 HTML 存档目录或只读 R2 导出索引）的环境里一键产出 **2,543 个候选的私有身份评估报告**，包含：
  1. **清单组装器**：从 `muse_candidates.csv` 筛选 `official_url` 非空行（记录精确筛选口径、总行数与非空网站行数），结合存档索引 CSV/JSONL（映射 `subject_id` 或 `church_id` → 本地 HTML 文件路径 + `source_url` + `fetched_at`，支持多页），生成私有 manifest JSONL；无存档的候选显式归类为 **C7 (`unarchived`)** 而非丢弃或混入 `no_comparable`。
  2. **报告与聚合统计**：调用卡 1 + 卡 2 逻辑，输出：
     - `stdout`：**仅计数 JSON**（`candidates_total`, `candidates_with_website`, `archived`, `unarchived`, `match`, `conflict`, `reject`, `no_comparable`, 按 `conflict_class` 分布、按 `evidence_source` 分布、按 `disposition` 分布、`checker_version`、`input_sha256`）—— 绝对不含任何私有字段；
     - 私有 JSONL 逐行证据文件（`0600`，`open("x")` 不覆盖）；
     - 私有 Markdown 摘要报告（`0600`，记录命令、UTC 时间、代码 commit SHA、输入文件 SHA-256、分子分母与覆盖限制、各类冲突计数与分层抽样复核模板——供业主按 `AGENTS.md` 做独立抽样人工校验）。
     - 私有 Muse 冲突待派输入文件（仅 `disposition == "muse_review"` 行，可直接喂给卡 3）。
- **输入文件（必读）**：
  - [scripts/check_website_identity.py](../../scripts/check_website_identity.py)
  - [docs/crawler_vs_muse_2026-11-03.md](../crawler_vs_muse_2026-11-03.md)（2,543 候选定义来源）
  - [analytics/scripts/build_seeds.py](../../analytics/scripts/build_seeds.py)（`CAND_COLS` 列名定义，确认 `candidate_id`、`candidate_name`、`city`、`state`、`street_address`、`official_url`、`phone` 等精确列名）
  - [scripts/muse_state_store.py](../../scripts/muse_state_store.py)（`analytics_private/v1/` 私有存储与权限约定）
  - `backend/scrapers_v2/identity.py`（卡 1）、`backend/scrapers_v2/identity_routing.py`（卡 2）
- **核心设计规格**：
  - CLI：`python3 -m scripts.build_candidate_identity_report --candidates PRIVATE_CANDS.csv --archive-index PRIVATE_INDEX.jsonl --output-dir PRIVATE_NEW_DIR [--directory-refs PRIVATE_DIR.csv]`
  - `--output-dir` 必须为**尚不存在的新目录**（或目录内目标文件用 `O_EXCL` 创建），权限 `0700`、内部文件 `0600`，绝不覆盖已有证据包。
  - `--candidates` 精确按 `build_seeds.py` `CAND_COLS` 读取：`subject_id = candidate_id`、`name = candidate_name`、`website = official_url`、`phone = phone`、`address = {streetAddress: street_address, addressLocality: city, addressRegion: state}`；过滤掉 `duplicate_of_church_id` 非空行时须在计数里**显式单列** `excluded_duplicates`（不得静默丢弃）。
  - 若提供可选 `--directory-refs`（例如从本地快照导出的目录教会列表），一并纳入卡 2 的 `CorpusIndex` 以检出候选与目录教会之间的 C4 碰撞。
  - 报告 Markdown 中必须带明确的**度量声明**：
    - 区分“回归覆盖计数”与“总体准确率”（`AGENTS.md`：确定性规则产出不能自证总体准确率，必须附独立分层抽样人工复核表头，含误报/漏报/走错堂点/过期/不支持错误分类）。
    - 明确列出 `archived / candidates_with_website` 覆盖率；未存档部分显式标为“未验证（unarchived）”，绝不算作通过。
- **完成标准（含验证命令与期望结果）**：
  1. 合成端到端测试覆盖：① 混合 JSON-LD/普通 HTML/C1–C7（含 `unarchived` 与重复候选排除项）的完整报告生成；② `output-dir` 已存在或目标文件已存在时非零退出且不破坏已有文件；③ 目录权限 `0700`、私有产物权限 `0600`；④ stdout/stderr 零隐私泄漏（输入中的候选名、地址、电话、URL、路径均不得出现）；⑤ 可选 `--directory-refs` 触发 C4b 跨目录碰撞计数。
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_candidate_identity_report.py -v`
     - 期望：全部 `PASSED`。
  2. 全量身份链路回归测试通过：
     - 命令：`python3 -m pytest -q tests/scrapers_v2/test_identity.py tests/scrapers_v2/test_identity_routing.py tests/scrapers_v2/test_candidate_identity_report.py && git diff --check`
     - 期望：全部 `PASSED`，`git diff --check` 无输出。
  3. PR 文档里提供给业主的私有环境实跑命令（不含任何真实凭据或路径泄露），且明确说明“本 PR 仅用合成数据验证脚本，真实 2,543 候选报告需业主在持有 `muse_candidates.csv` 与存档 HTML 的私有环境运行”。
- **约束**：
  - 零网络调用、零数据库直连、零 R2 写入、零付费调用、不新增依赖。
  - 严禁把任何真实 `muse_candidates.csv`、HTML 样本或生成的私有报告提交到 git。
  - 错误路径严禁回显输入内容、文件名或 traceback 中的私有字段（参照 `check_website_identity.py:60-62`）。
- **不做什么**：
  - 不在脚本中发起 HTTP 抓取来补齐 `unarchived` 候选（需业主按 Q5 另行决定）。
  - 不读取生产 Supabase 或修改任何 R2 对象。
  - 不把脚本产出直接接入 `publish_verified.py`。
- **已知坑**：
  - `muse_candidates.csv` 中部分候选有 `duplicate_of_church_id`、`possible_match_church_id` 或 `official_url` 为空（总候选 2,628 中仅 2,543 有网站，且随新 WP 入库数字会动态变化！）——脚本绝不能硬编码 `2543`，必须按输入文件实时统计并记录 `input_sha256` 与观察日期。
  - `muse_candidates.csv` 的 `state` 列在早期 v2 行里可能为空或隐含 `CA`：若参考记录缺少 `state`，不得擅自硬填 `CA` 导致误触发跨州冲突，应在地址/跨州比对时将其视为 `None`（缺少州字段则跳过 C3 跨州判定）。
  - 已发布候选在生产库对应 `source = 'muse'`、`external_id = candidate_id`，其 R2 存档索引的键可能是 `church_id` 而非 `candidate_id`；`--archive-index` 应允许用 `subject_id`（优先）或经由可选映射表关联，并在文档说明导出方式。
- **PR 格式**：分支 `agent/103-candidate-private-report`，标题 `Add offline private identity report builder for Muse candidates (#103)`，首行 `Refs #103`。

---

## 5. 验收与后续步骤

1. **业主审阅本文档**，重点拍板第 3 节的 **Q1–Q7**（特别是 Q1 多堂点策略、Q2 候选复核通道、Q3 错误 `website` 清理方式、Q5 未存档候选策略）。
2. 按 **卡 1 → 卡 2 → 卡 3 & 卡 4** 顺序将任务卡交给编码 agent 逐卡开 PR、逐卡审阅合并。
3. 卡 4 合并后，由业主在私有环境对真实 `muse_candidates.csv` + 已有存档跑出首份私有报告，抽取分层样本做独立人工校验，确认误报率达标后再评估是否另开 PR 将 `identity` 接入运行态提取流水线（Q7）。
