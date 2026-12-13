# structure-intake 结构式提取

从文献 PDF / 截图 / 图片中框选结构式、识别为分子，并在 ChemDraw（ACS1996 样式）里重绘，
复制结果可直接粘贴回 ChemDraw。默认尽量直接保留原图 2D 坐标而不经 SMILES 往返重排；
针对杂原子桥环、螺环与笼状骨架等难例，内置零 SFT 多模型共识、Top-3 候选切换与按需「深度多模型求解」。

这是 OCSR-complex benchmark 项目衍生出的独立工具。

## 安装

下载 [StructureIntake-Setup.exe](https://github.com/geminaldiol2333-commits/structure-intake/releases/latest) 并运行。
安装到当前用户目录，不需要管理员权限。向导里可以勾选：

- 桌面快捷方式
- 开始菜单
- 右键菜单（PDF 和图片上显示「用结构式提取打开」）

安装程序会准备 Python 3.14、CUDA 版 PyTorch、识别库，并下载约 2 GB 的模型（本机已经有的会跳过）。
重绘需要本机已经安装 ChemDraw。识别使用 NVIDIA 显卡。

## 复杂骨架增强（零 SFT）

无需微调模型、不额外占用游戏/主力机高显存，即可提升杂原子桥环、螺环与笼状骨架的识别率与可用率：

- **Fast 共识模式**（复杂环系、低置信或彩色墨迹时自动触发）：联合 `MolNexTR`、保手性 TTA（`pad_wide` 留白、`±8°` 旋转与 V2000 逆旋转、彩色墨迹去色归一化）、`MolScribe` 与可选 `COMO`，并对过价中性碳执行单键交叉保守修复。
- **深度多模型求解**（界面点击「深度多模型求解」，对应 `POST /api/deep-recognize`）：在独立 CPU 子进程中追加调用可选 `DECIMER`（0 MB 额外 GPU 显存）。
- **投票与交互**：采用连通性优先投票，并在同骨架平票时优先保留干净 2D 图的立体构型；界面输出去重后的 Top-3 候选（可直接切换 `候选 1 / 2 / 3` 复制进 ChemDraw），并展示骨架标签（如 `杂原子笼状骨架`、`杂原子桥环`、`螺环`）与一致性状态（`多模型一致`、`骨架一致（请核对立体）`、`模型分歧（已备选多候选）`）。

在 `OCSR-complex` 50 例杂原子桥环/螺环/笼状骨架子集上的对比评测：

| 方案 | Exact 精确匹配 | Connectivity 骨架一致 |
|---|---|---|
| 基线 `MolNexTR` | `7/50 (14.0%)` | `11/50 (22.0%)` |
| Fast Top-1 (`MN+TTA+MS+CO`) | `11/50 (22.0%)` | `17/50 (34.0%)` |
| Fast Top-3 | `13/50 (26.0%)` | `20/50 (40.0%)` |
| Deep Top-1 (`+DECIMER`) | `14/50 (28.0%)` | `31/50 (62.0%)` |
| Deep Top-3 | `16/50 (32.0%)` | `33/50 (66.0%)` |

另据 `box_eval.py --method ink` 在 `gt.json`（229 个标注结构）上的框选评测：检出 `225/229 (98.3%)`、完整 `212/229 (92.6%)`、精确率 `98.3%`。

## 布局

| 路径 | 内容 |
|---|---|
| `scratch/intake-v0.1/` | 主程序（beta）。`app.py` 是服务 + 逻辑，`index.html` 是界面（含 Top-3 候选切换、复核标记与深度多模型求解），双击 `打开.vbs` 启动桌面窗口（端口 8766）。 |
| `scratch/intake-v0.1/consensus.py` | 零 SFT 多引擎共识、保手性 TTA、交叉键价态修复、可选 `COMO` 与 `DECIMER` CPU 子进程集成。 |
| `scratch/intake-prototypes/` | 原型与共用渲染层。`prototype.py` 里有 MolNexTR/MolScribe 封装、molblock 组装、ChemDraw 渲染；`comparison_page.py` + `比较页.vbs` 是早期对比窗口（端口 8765）。 |
| `scratch/intake-v0.1/boxes.py` | 页面墨迹框选（矢量页和位图页通用）：墨迹分组、堆叠化学子标签保留、实线/长虚线分割线与粗键区分、笔画特征过滤。 |
| `scratch/intake-eval/` | 评测。`box_eval.py`（人工标注框选评测）、`bench_recognition.py`（benchmark 图识别率）、`ui_smoke.py`（无头端到端检查）、`gt.json`（229 个结构 / 20 页标注）。 |
| `.cursor/skills/verify-intake/` | 对比窗口的验收技能。 |
| `.cursor/skills/verify-extract/` | 提取窗口的验收技能（打开、拒绝、复制、翻页、截图、框选）。 |
| `scratch/arena-window/` | 窗口启动方案的综合记录。 |
| `scratch/_backup_2026-11-16/` | 改造前备份。 |

## 运行

双击 `scratch/intake-v0.1/打开.vbs`。第一次识别会加载 MolNexTR（CUDA）。

依赖（本机）：Python 3.14、PyMuPDF、OpenCV、RDKit、MolNexTR、MolScribe、pywebview、pywin32、ChemDraw COM（可选增强：COMO、DECIMER 独立虚拟环境）。
`prototype.py` 与 `consensus.py` 均按「**环境变量 → 本机默认路径 → `%LOCALAPPDATA%\StructureIntake\models\`**」顺序查找模型，换机器可直接通过环境变量指定（可选模型未安装时会自动优雅降级，不影响主流程）：

- 核心模型：`MOLNEXTR_CKPT`、`MOLSCRIBE_CKPT`
- 可选增强：`COMO_CKPT`、`DECIMER_PYTHON` + `DECIMER_MODEL_DIR`

## 评测命令

```bash
# 框选评测（对 gt.json 的 20 个标注页；--method ink 为当前检测器，current 为旧矢量管线）
python scratch/intake-eval/box_eval.py --method ink

# benchmark 识别率（ACS1996 726 张 v0 图；graph=窗口实际产出，model=MolNexTR 自带 SMILES）
python scratch/intake-eval/bench_recognition.py --variants v0_orig --out scratch/intake-eval/out/bench

# 无头端到端检查（不弹窗口，不碰剪贴板）
python scratch/intake-eval/ui_smoke.py <pdf 或图片>
```

标注（`gt.json`）由 `gt_raw.jsonl` 生成：`python scratch/intake-eval/build_gt.py`。
`gt_raw.jsonl` 里的 `inkpick` 引用当前检测器的框编号，改了检测器后标注可能需要重对。

## 已知限制

- 纯位图 PDF（整页扫描 / 位图 SI）整份拒绝，需要接位图页检测模型。
- 反应机理简图会出框（由识别门槛兜底）。
- 折线图图片会被 MolNexTR 收下（置信度虚高）。
- 图片输入仍是整张交给模型；一图多结构需用「框选」手动框。
- 3D 球棍/晶体渲染图、双核金属配合物（如 `Rh2` 桨轮）与期刊图标可能被框选。
- 反应条件表中紧邻并排的结构偶尔会合为一个框，需用「框选」工具手动重框。
- 深度模式中 `DECIMER` 仅输出 SMILES，偶发在骨架不同时压过单票正确的 2D 图模型（如 `COMO`），此时可在界面直接切到 `候选 2 / 3` 复制。
