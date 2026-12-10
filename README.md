# Bench Replay

Bench Replay 是芯构平台的第二款工具。它把台架 CSV 转换成 Spectre 激励，用于回放供电与负载变化、对齐记录和仿真波形，以及封存并复跑测试工况。

[下载 MIT 预览版 ZIP](https://github.com/ChipArch2026/bench-replay/releases/download/v0.8.1-preview.1/bench-replay-0.8.1-preview.1-MIT.zip) · [发布说明和校验文件](https://github.com/ChipArch2026/bench-replay/releases/tag/v0.8.1-preview.1) · [MIT 许可证](LICENSE)

芯构平台的第一款工具是 [Chip Studio](https://github.com/ChipArch2026/chip-studio)。

## 0.8.1-preview.1 使用说明


Bench Replay 把记录下来的供电电压和负载电流转换成 Spectre 激励。你可以按同一个触发时刻对齐记录与仿真，在报告里检查掉压、峰值和恢复时间，也可以封存已配置的工况供后续复跑。

## 第一次运行

解压 ZIP，在解压后的目录打开 PowerShell 或终端。离线分析需要 Python 3.9 或更高版本，使用 Python 自带的标准库。下面用 `python` 运行。Linux 上若命令名为 `python3`，请替换每条命令开头的 `python`。

```text
python --version
python bench_replay.py --version
python demo_transient.py first-run --case repeated --analyze-only
```

在浏览器打开 `first-run/repeated/result/report.html`。选择供电、负载或输出通道，把鼠标移到波形上查看时间和数值。这个软件生成的例子包含 701 个样点，报告应检出 3 次负载脉冲。重复运行时换一个输出目录名。

## 把电源记录带进 Spectre

在能启动 Spectre 的 Linux 或 WSL 中解压同一份 ZIP。稳压芯片例使用随包的通用 MOS1 教学模型，供电与负载由软件生成。

```text
python bench_replay.py import-csv examples/ldo-input.csv ldo-capture --csv-map examples/ldo-csv-map.json --test LDO --origin synthetic
python bench_replay.py replay ldo-capture examples/ldo-preview.scs ldo-replay --test-plan examples/ldo-preview-plan.json
```

如果 Spectre 不在 PATH 中，给第二条命令追加 `--spectre` 和本机可执行文件的路径。先在同一个终端用 `spectre -W` 核对本地安装。

打开 `ldo-replay/report.html`。选中 `vin_v` 可核对送进仿真的供电波形，`load_a` 显示 8 到 14 µA 的负载阶跃，`vout_v` 显示 Spectre 的输出。横轴以负载达到 11 µA 的时刻为零。Spectre 25.1 的样例输出最低约 0.799 V，按配置的阶跃前基准窗口测得跌落约 48 mV。

| 文件 | 用途 |
| --- | --- |
| `ldo-capture/original.csv`、`csv-map.json`、`waveform.csv` | 保存 CSV 原件、实际使用的换算和规范化的波形 |
| `ldo-replay/input.scs`、`stimulus_INPUT.pwl`、`stimulus_LOAD.pwl` | 查看送给 Spectre 的测试台、供电和负载 |
| `ldo-replay/report.html`、`comparison.csv`、`spectre_vout_v.csv` | 浏览对齐波形和测量，导出对照与原生输出 |
| `ldo-replay/verification.json`、`spectre.log` | 查找测量结果、输入指纹和仿真日志 |

## 换成自己的记录

1. 导出使用同一时基的 CSV，保留表头。标准列名使用 `time_s` 和信号名称，激励使用伏或安。原始表头含单位时，复制 `examples/ldo-csv-map.json` 并将 `source` 改成实际列名。例中微秒乘 `1e-6`、毫伏乘 `1e-3`、微安乘 `1e-6`。映射以外的列会略过。支持 UTF-8、UTF-8 BOM，以及用逗号、分号或制表符分隔的表格。
2. 复制 `examples/ldo-preview-plan.json`，按测试修改信号名称、单位、触发门限、测量窗口及限值。离线分析的测量只引用 CSV 中已有信号。需要实测和仿真曲线同图比较时，在 CSV 保留测得的输出列，并在 `outputs` 里把同名列映射到 Spectre 保存的节点。
3. 复制自己的 Spectre 测试台，把需要回放的电源和负载各留一个独占的占位行，例如 `@@INPUT@@` 和 `@@LOAD@@`，把瞬态结束时间写成 `@@STOP_S@@`。配置对应的 `stimuli`。电流方向从 `nodes` 的第一个节点流向第二个。Spectre 和工艺模型使用自己的安装环境。

常见报错包括重复或逆序的时间、无效数值以及表头拼写不一致。把单位行或采集元数据移出 CSV，保留一行表头和至少五个按时间严格递增的样点。回放失败时查看输出目录的 `spectre.log` 或 `console.log`。仿真结束后，以报告里的限值结果为准。

## 封存与复跑

下面的例子封存温度、负载、模型参数和测量规则。两次复跑后打开 `conditions-check/report.html` 查看差异。

```text
python bench_replay.py freeze-case examples/conditions-plan.json conditions-bundle
python bench_replay.py run-case conditions-bundle run-a
python bench_replay.py run-case conditions-bundle run-b
python bench_replay.py compare-case conditions-bundle run-a run-b conditions-check
```

封存目录可能拷贝测试台引用的模型和输入文件。涉及 PDK 和项目数据时，按所属工程的许可范围共享归档。

## 预览范围和反馈

- 已验证的环境为 Windows 上的 Python 3.12 离线分析，以及 Rocky Linux 9 WSL 上的 Python 3.9 和 Spectre 25.1。原生回放依赖本机 Spectre 及可用许可证。
- 本预览支持离线分析、Spectre 回放以及工况复跑。仪器直连仍处于逐型号验证阶段。跨设备时间同步由原始记录或导入前的处理提供。
- 通过「芯构」公众号反馈时，附上 Bench Replay 版本、系统、Python 或 Spectre 版本、执行命令、报错和可复现的脱敏 CSV 表头。完整日志和模型请按工程的分享权限处理。

发行内容由 Bench Replay 的 Python 脚本、教学网表和合成样例组成。Spectre、PDK 和厂商驱动由各自供应商提供。包内 `MANIFEST.json` 记录文件哈希，下载页旁的 `SHA256SUMS.txt` 记录整包 SHA-256。

## 开源许可

Bench Replay 的源码、随包文档和教学示例采用 MIT License，版权署名为「2026 芯构」。使用、修改和再分发时请保留 [许可证及版权声明](LICENSE)。Cadence Spectre、PDK 和独立安装的仪器驱动适用各自的许可。
