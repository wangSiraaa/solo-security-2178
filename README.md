# 刮刮券来历、库存交割与兑换演练

一个零第三方依赖的本地 Python + SQLite + 原生网页演练系统，覆盖：

1. **材料登记**：来料批次、数量、消耗。
2. **密封来源与封包印制**：本地测试适配器签发独立来源、补种记录和连续使用见证；服务只信签名来历，不按暗码“长得随机”判断来源。
3. **库存交割**：封条、原批次/独立来源核验、库房交接单、柜台收货回执。
4. **顾客领取与兑换**：公开票号可查询，暗码只存 HMAC 指纹；兑换记录对暗码指纹加唯一约束。
5. **事故更正**：同备份导致双机共用旧段、确认重印后，已兑现/已领取/未领取券分别处理；回执可只改指向另一叠，原叠留查但不再算该柜台已签收。

## 运行

需要 Python 3.11+，无需安装依赖。

```bash
# 终端完整演练（默认写入 data/demo.db，并重置该演练库）
python run.py demo

# 或使用模块入口
python -m coupon_demo demo --db data/demo.db

# 本地网页/API（以下两种等价；无参数默认启动 127.0.0.1:8000）
python run.py
python run.py serve --db data/demo.db --host 127.0.0.1 --port 8000
# 或允许端口映射/预览：./start.sh（默认 0.0.0.0:8000，可用 PORT 覆盖）
# 打开 http://127.0.0.1:8000
```

运行测试：

```bash
python -m unittest discover -s tests -v
```

## 承保账房：连带保管事故赔付（第 7 块）

同一叠券在甲、乙两本交接账里出现，两家签的是**同一份连带保管约定**。承保账房是与券台账**相互独立**的模块（独立的 `ins_*` 表），自己掌握承保范围、合格受偿人和实际保证金余额；它只读取券侧的**公开**保管/来历事实（回执、交接单、更正、公开票号状态），**从不接收、存储或回显任何暗码或暗码指纹**。给账房的材料只引用公共批次号（如 `LOT-INCIDENT`）、结算单与回执 ID。

### 两种只能二选一的结算服务

一个账房通过 `select_settlement_service` 选定且只能选定一种；每张划款凭据都记录所选服务代码、决策规则和证据，可从凭据反查为什么选它：

| 服务代码 | 第 2 格（责任分不清） | 第 3 格（历史收货材料补齐、可归责） |
| --- | --- | --- |
| `common_guarantee_first`（共同担保先行） | 有正式损失证明的到柜急单**先于**维修，从共同担保金垫付；保留对责任方的**追偿债权**；共同担保不足时维修依法**记欠** | 责任方单独保证金补足共同担保（追偿落地），补足后再清偿维修欠款 |
| `responsible_deposit_first`（责任保证金先行） | 未归责的损失申请**留办**（`pending_attribution`），不垫付、错过当日上午采购则记 `missed`；只许共同担保支付的已核准维修仍从共同担保支付 | 直接从责任方自己的保证金赔付，未归责申请再处理 |

两种服务最终经济结果一致：1000 元损失落在责任方，500 元维修由共同担保承担。

### 三格演练的固定事实

- 共同担保金开户 1000 元；甲、乙单独保证金各 2000 元（足额）。
- 同一笔**已确认损失的 1000 元索赔**，合格受偿人在第 2 格持正式损失证明到柜，当日上午有一次实际补发采购（转款晚了就错过）。
- 同格另有一笔**已核准、只许共同担保支付**的 500 元应急维修，可依法记欠；合同规定**有正式损失证明且能按所选制度结算的到柜索赔先于该维修**。
- 第 3 格两家都补来真实历史收货材料，按**更正后的收货链 + 损失时点**确定甲为责任方。

### 关键不变量

- **不重复赔付**：`ins_disbursements` 对 `(claim_id, slot_no)` 有唯一约束，加上按索赔整体的判重；重复提交（同 `claim_ref` 幂等返回）或重开软件再跑都不会再赔一笔。
- **已兑付福利不能借事故重领**：对已 `redeemed` 的公开票号提交索赔会被拒（409），柜台原账福利保留。
- **模拟资金账恒等**：`ACCT-SIM-FUND` 余额始终等于共同担保 + 各单独保证金的可用余额之和。
- **每格可查**：`slot_report(slot)` 给出该格的实际账户余额、采购凭证（`funded`/`missed`）、未付款项、划款凭据和该格结束时的索赔状态快照（不被后续格改写历史）。
- **交割前重判**：验收变体把损失时点放到交割/柜台签收之前，重判后**只取消该申请人的受偿资格**（`denied`），即使账上有余额也不划款；维修受偿人与各方余额不受影响。

### 账房 API / CLI

```bash
# 终端三格演练（默认共同担保先行）
python -m coupon_demo office --db data/office.db \
  --service common_guarantee_first
# 责任保证金先行
python -m coupon_demo office --db data/office.db \
  --service responsible_deposit_first
# 验收变体：损失时点放到交割前
python -m coupon_demo office --db data/office.db --pre-delivery-loss
```

- `POST /api/office/settlement-service`：二选一选定结算服务（重复选择报冲突）。
- `POST /api/office/contract`、`/api/office/parties`、`/api/office/fund`、`/api/office/coverage`、`/api/office/payees`：登记连带约定、各方保证金、模拟资金账、承保范围与合格受偿人。
- `POST /api/office/claims`：提交索赔（引用公开票号/批次/回执；同 `claim_ref` 幂等）。
- `POST /api/office/claims/{id}/investigation`：记录核查（`unattributed`/`attributed`/`claimant_ineligible`），自动比对损失时点与回执签收时间。
- `POST /api/office/slots/{n}/process`：结算某一格（幂等，可安全重跑）。
- `GET /api/office/slots/{n}`：该格余额、采购凭证、未付款项与凭据。
- `GET /api/office/state`：账房完整状态（已脱敏，无暗码/指纹）。
- `GET /api/office/receipts/{id}/custody`：同一回执**当前指向**、更正前证明的**历史交割**与交接/更正链。
- `POST /api/office/demo/seed`：在券事故之上一键建账房并跑完三格（可传 `pre_delivery_loss`）。

网页第 7 块“承保账房”面板可选择结算服务、一键三格演练并查看余额、索赔、划款凭据与债务。


网页右上角可点 **“一键完整演练”**。印制结果会一次性显示几张演示暗码，用于模拟实物覆盖层；通用状态接口和页面不会返回顾客提交的暗码或暗码指纹。

## 业务结论：恢复后哪一叠能发到柜台？

不是简单按“甲机/乙机”或公开票号判断，而是同时满足：

- 来历为以下之一：
  - 亲眼见证装入的**全新独立来源**；或
  - 有旧机专属连续签名见证 + 完好实物封条 + 旧交接单齐全，从而保住的**可证原批次**；
- 该段没有被确认两机共用并重印，券暗码没有跨叠重复；
- 封条完好；
- 库房交接完成，且该叠持有当前有效的柜台收货回执。

因此：

- **新种子站优先路径**：冻结两机旧段后，乙机用新独立来源印出的新叠，在封条和柜台签收齐全后可以发。甲机昨夜旧叠不会被新种子“补证”，仍须旧柜核验和交接单补齐。
- **旧柜优先路径**：若末份甲机专属连续记录和封条核验通过，且之后旧交接单齐全、没有乙机同段重印，甲机实名预订叠可以交割/发给已预订顾客；乙机临时活动券在独立来源建立前不能借用旧段形成可收兑券。
- **一旦确认乙机已从同一旧段印过同一段**：甲、乙两叠的重叠暗码不是两张独立券。未领取券隔离，已领取未兑现券冻结核查，已兑现福利保留原记录且不能靠重启/重开软件再发一份。
- 更正柜台回执指向另一叠后，原叠仍可继续查验，但没有当前有效回执，不能当成该柜台已经领走的券。

一键演练最终可交割的是干净独立叠 `STACK-HAPPY` 和事故后新来源/回执更正叠 `STACK-B-NEW`；`STACK-A-RESERVED` 与 `STACK-B-OLD-REPRINT` 均在核查/隔离中。

## 两种后续的更正矩阵

| 券在发现问题时的状态 | “旧交接单后来齐全” | “确认另一台已重印同一段” |
| --- | --- | --- |
| 未领取（`printed`/`reserved`/`in_inventory`/`at_counter`） | 补交接链；无重印时转 `at_counter`，可正常领取 | `quarantined`，建独立来源换发单，不得发柜台/顾客 |
| 已领取、未兑现（`claimed`） | 补记 `late_handoff_regularized_claimed`，持有事实有效 | `review_hold` + `reprint_claimed_freeze`，冻结兑换并建更正/换发单 |
| 已兑现（`redeemed`） | 兑换和福利记录不变 | 状态仍为 `redeemed`，更正为 `honored_no_reissue`；不建自动换发单，重启数据库也不能二次兑现 |

## 主要本地 API

所有写接口均为 JSON POST；错误返回 `{ok:false,error,message,details}`。

- `POST /api/materials`：登记来料。
- `POST /api/backups` / `POST /api/backups/restore`：建立/恢复共用备份。
- `POST /api/station/new-seed`：新种子站：装独立源并冻结旧段。
- `POST /api/station/old-cabinet`：旧柜核验封条和旧机专属连续见证。
- `POST /api/packets/print`：封包印制并签发连续使用见证。
- `POST /api/handoffs`、`POST /api/handoffs/{id}/complete`：交接单与“后来齐全”。
- `POST /api/deliver`：正常库存交割和柜台签收。
- `POST /api/coupons/{ticket}/claim`：柜台领取；`.../legacy-claim`：补录回执未全前已发生的领取。
- `POST /api/redeem`：顾客暗码兑换。请求暗码不会回显或写审计。
- `POST /api/segments/{id}/witness`：把段见证更正为两机共用/确认重印，并自动办券更正。
- `POST /api/segments/{id}/confirm-reprint`：根据双机签名见证和重复暗码指纹认定重印。
- `POST /api/receipts/{id}/retarget`：只把柜台回执当前指向改成另一叠，保留原叠审计。
- `GET /api/state`：读取完整公开状态（暗码和暗码指纹已从见证读模型中脱敏）。
- `GET /api/evaluate?ticket_no=...&counter_id=...`：查看某券能否领取/兑换及阻塞原因。
- `GET /api/segments/{id}/continuation?machine_id=...`：该机器能否继续原段。

## 设计说明

- `LocalSealedSourceAdapter` 使用本地 HMAC 密钥模拟密封源的签名；真实系统应替换为 HSM/密封服务的验签客户端。服务不把“数值看起来随机”作为来历证明。
- 明文暗码只由印制结果/一次性打印清单返回；数据库仅保存 HMAC 暗码指纹。
- `redemptions.secret_hash` 有唯一约束，因此同一暗码即使贴在两个不同公开票号下，也只能成功兑现一次。
- SQLite 文件持久化；“重开软件”只会重新读取已提交的兑换和更正记录，不会重置福利状态。
