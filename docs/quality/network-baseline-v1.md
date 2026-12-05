# Garden 原生网络质量与资源基线

语料在 Garden 自有回环服务运行。服务由 `scripts/network_baseline_cases.py` 的普通用户进程启动。协议输入与独立评分清单分别版本化，样本随仓库许可分发。采集命令只读取观察输入。留出的 HTTP/1.0、未知应用响应、带预告文本的 SSH 三个案例在保存快照之后与真值合并。宿主 OS 真值来自独立的本机标准系统记录。容器 Linux 与宿主 Windows 记录用于合成归属测试。[真值清单](network-corpus-v1.json) · [规则出处与字段](../versions/v3.0/v2.5.0.md) · [OS 归属规则](../versions/v3.0/v2.6.0.md)

[本版分项数据与平台结果](network-results-v1.json)保留各平台分母、原始资源样本、独立对照、输入和文件摘要。Windows 检出使用 CRLF，源文件摘要按实际字节记录。

## 复算

从仓库根目录安装现有项目依赖。在 PowerShell 使用同等命令和新路径。目录可放在系统临时目录。采集和资源脚本各自创建全新数据库，再走当前 ASGI 路由及真实回环套接字。保留第一次输出，复测使用新目录。

~~~bash
net_evidence="$(mktemp -d)"
garden network system-record network-corpus-v1 127.0.0.1 fixture-machine host native-system-record \
  > "$net_evidence/system-record.json"
python -m scripts.network_baseline capture --output "$net_evidence/capture"
python -m scripts.network_baseline score \
  --truth docs/quality/network-corpus-v1.json \
  --snapshot "$net_evidence/capture/network-observations.json" \
  --system-record "$net_evidence/system-record.json" \
  --output "$net_evidence/network-quality.json"
python -m scripts.network_baseline benchmark --output "$net_evidence/resources"
~~~

采集文件保存运行快照、证据种类与规则修订、fixture 接收数、环境与被测提交。评分仅需要 Python 标准库、真值清单、原始快照和本机系统记录。结果保存三项输入的 SHA-256。采集异常退出仍保留已取得的数据。分数与 Web `quality-v1` 的六维门禁是两个独立数据集。[Web 质量门禁](README.md)

| 字段 | 算法 |
| --- | --- |
| 确定结论准确率 | 正确 /（正确 + 错误）。没有确定结论时 `value: null`，人读显示 N/A |
| 已知真值分布 | 正确、错误、未知、未尝试分别计数，四类之和为有真值项数 |
| 预期未知 | 静默、隐藏版本、未知应用等单列，显示保持未知、错误断言和实际未尝试 |
| 无可知真值 | 独立计数，适用于完全未提供产品版本真值的反例 |
| 覆盖 | 已尝试端点 / 计划端点。明确排除的端点列入未尝试案例，计入范围标记，分母只含计划内端点 |

资源脚本先生成 79 个完成的历史运行共 10,000 条观察。首页取最新 20 个运行。逐个请求 79 份标准单轮 JSON，检查版本、运行 ID、可解析性与记录数。批次使用 128 个真实回环 TCP 监听器以及一个范围外监听器。一次预热、三次正式测量，保留原值和中位数。计时从调用入口到解析及核对结束，历史造数计时在外。峰值内存按每次测量 `tracemalloc` 的 Python 分配峰值，计时包含追踪开销。这些数据衡量同机固定样例的本地开销。

## 独立 Nmap 对照

比较只使用已保存的外部工具结果。可选 `capture --nmap /absolute/path/to/nmap` 会在它自己建立的同一回环位置、同一时段，对同一个监听端口与同一个已释放端口做 TCP connect 对照。保存独立 XML、版本、范围和配置，Garden 的识别与计分只读 Garden 快照。本次对照仅核对该对端点的 TCP 状态。其他协议、OS 和外部网络的对照待取同条件数据。[Nmap Connect 语义](https://nmap.org/book/man-port-scanning-techniques.html) · [输出格式](https://nmap.org/book/man-output.html)

## 按工作任务核对差距

| 用户任务 | 可核对样本 | Garden 当前输出与缺口 | 后续验收 |
| --- | --- | --- | --- |
| 把明确授权的端点交给同事复查 | `tcp-ready` 与 `tcp-refusal` 的 Nmap XML 及 Garden 运行 | 两个结果可按相同地址、端口关联。Garden 等待操作者选定端点，默认端口清单和 Nmap XML 工作流暂无对应入口 | 准备有权使用的历史 XML 与调用方字段表，核对保留的状态、时间和观测位置 |
| 在变更窗口确认 UDP 服务 | `dns-answer`、`dns-silence`、`udp-no-health` | 管理的 DNS A 健康记录能核对正常应答。其他 UDP 应用缺真实协议观察，静默保留未知 | 提供实际自有 UDP 服务、合法正常请求与静默样本，逐项核对 |
| 确认服务协议及发布版本 | `http-native`、`ssh-explicit`、`ssh-hidden`、`holdout-type` | HTTP/SSH 已有协议与明确版本证据。TLS 后的 HTTP 与其他服务协议缺独立样本和规则 | 用给定信任链、已知版本和非默认端口的自有服务固定正反例 |
| 区分入口代理、容器与宿主 | `layer-conflict`、v2.6 自有实际容器与代理实测 | 可归属的明确声明产生 OS 候选。只有软件名时，资产方仍需核对系统身份 | 在确认宿主与代理关系的资产上，用未交给识别器的系统记录核对候选 |
| 区分缺采与真实变化 | v2.7 两次真实回环和不同观察位置样本 | Garden 已保存前后证据和范围缺口，跨工具长期数据接入待用户样本确定 | 用两次被授权的外部快照逐行验证时间窗、位置变化和未知字段 |

主动网段普查、任意协议枚举、主动 OS 指纹和脚本扩展目前只有需求假设。将实际操作者、授权范围、最小可核对样本与交付用途记录后再决定优先级。[前版比较和交付样本](../versions/v3.0/v2.7.0.md) · [Nmap 功能目录](https://nmap.org/book/man.html)
