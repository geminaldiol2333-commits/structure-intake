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
- **深度多模型求解**（界面点击「深度多模型求解」，对应 `POST /api/deep-recognize`）：优先在进程内调用纯 PyTorch CUDA 版 `decimer-torch`（支持 Top-3 Beam Search，免 TensorFlow 依赖、冷加载约 0.5 秒），未安装时自动回退到独立 CPU 子进程中的 `DECIMER`。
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

## 位图检测、差异高亮与反应式拼装（v0.3）

- **混合位图与多结构检测（`detector.py` + `boxes.py`）**：
  - 自动区分「原生数字 PDF 页」、「含嵌入位图混合页」与「纯扫描/位图页」；对扫描灰底自动执行局部背景白化。
  - 可选加载轻量化 `UniParser/MolDetv2` ONNX 权重（`960_doc` 10.3 MB + `640_general` 10.1 MB，默认经 `onnxruntime` CPU 推理、0 MB 额外显存、免 `ultralytics` 依赖）：实现纯位图 PDF 检出、一图多结构/反应式截图自动拆框、折线图/3D 球棍图/期刊图标前置拒识，以及条件表紧邻并排框自动切分。权重遵循原仓库 `CC-BY-NC-SA-4.0` 非商用协议；未安装权重或设置 `MOLDET_DISABLE=1` 时自动回退至内置自适应 OpenCV 位图管线。
- **三合一无损 SVG 差异高亮与原图叠影（`diff_highlight.py`）**：
  - 零额外 ChemDraw COM 调用，直接读取渲染产出的 CDXML 原子/键/标签坐标投影至 ChemDraw PNG，在界面上可开关地标注 **骨架/元素/键级差异（红）**、**`R/S` 与 `E/Z` 立体构型差异（紫）**、**`review_notes` 过价/自由基/跨环超长错连键异常位点（橙）** 与 **候选 1 争议位点（虚线）**，并支持 **重绘图 / 叠影滑块 / 原图** 一键切换比对；剪贴板 `VjCD` 数据保持 100% 纯净 ACS1996 无染色。
- **双模式向 `scheme-intake` 演进（`scheme.py`）**：
  - 自动检测单页 PDF 或反应式截图中的横向/纵向单向箭头（`→`）与可逆平衡箭头（`⇌`），将识别框编组为 `反应物 + 反应物 ──[试剂/条件]──▶ 产物` 步骤，并自动读取箭头上下方条件文本（原生 PDF 读文字层，位图/截图在检测到 `Tesseract` 时轻量 OCR，均支持界面直接编辑与点框调整角色）。
  - 支持按各框用户当前选定的候选分子，一键拼装为带 `<scheme><step>` 语义的 **ChemDraw 原生可编辑 ACS1996 反应式**（复制 `ChemDraw Interchange Format`、`RXN` 与 `Reaction SMILES`）。

## 布局

| 路径 | 内容 |
|---|---|
| `scratch/intake-v0.1/` | 主程序（v0.3）。`app.py` 是服务 + 逻辑，`index.html` 是双模式界面（含 Top-3 差异高亮、原图叠影、深度求解与反应式拼装），双击 `打开.vbs` 启动桌面窗口（端口 8766）。 |
| `scratch/intake-v0.1/detector.py` | 混合位图/扫描 PDF/多结构截图检测器（`MolDetv2` ONNX CPU 推理 + 扫描底灰白化 + 粘连拆框 + 3D/折线图过滤）。 |
| `scratch/intake-v0.1/diff_highlight.py` | CDXML 亚像素坐标投影、RDKit MCS/立体构型差异比对、`review_notes` 异常原子/长键精确定位。 |
| `scratch/intake-v0.1/scheme.py` | 反应箭头检测、反应物/试剂/产物步骤编组、条件文本提取与 ChemDraw 原生 `<CDXML>` / `$RXN` 反应式拼装。 |
| `scratch/intake-v0.1/consensus.py` | 零 SFT 多引擎共识、保手性 TTA、交叉键价态修复、可选 `COMO` 与 `decimer-torch` / `DECIMER` 集成。 |
| `scratch/intake-prototypes/` | 原型与共用渲染层。`prototype.py` 里有 MolNexTR/MolScribe 封装、molblock 组装、ChemDraw 单分子与反应 CDXML 渲染；`comparison_page.py` + `比较页.vbs` 是早期对比窗口（端口 8765）。 |
| `scratch/intake-v0.1/boxes.py` | 页面墨迹框选（矢量页与自适应位图页通用）：墨迹分组、堆叠化学子标签保留、纯视觉文本行剥离、实线/长虚线分割线区分与混合检测路由。 |
| `scratch/intake-eval/` | 评测。`box_eval.py`（人工标注框选与纯位图模拟评测）、`eval_features_v03.py`（v0.3 专项验证）、`bench_recognition.py`（benchmark 识别率）、`ui_smoke.py`（无头端到端检查）、`gt.json`（229 个结构 / 20 页标注）。 |
| `.cursor/skills/verify-intake/` | 对比窗口的验收技能。 |
| `.cursor/skills/verify-extract/` | 提取窗口的验收技能（打开、拒绝、复制、翻页、截图、框选）。 |
| `scratch/arena-window/` | 窗口启动方案的综合记录。 |
| `scratch/_backup_2026-11-16/` | 改造前备份。 |

## 运行

双击 `scratch/intake-v0.1/打开.vbs`。第一次识别会加载 MolNexTR（CUDA）。

依赖（本机）：Python 3.14、PyMuPDF、OpenCV、RDKit、MolNexTR、MolScribe、pywebview、pywin32、ChemDraw COM（可选增强：COMO、DECIMER 独立虚拟环境）。
`prototype.py` 与 `consensus.py` 均按「**环境变量 → 本机默认路径 → `%LOCALAPPDATA%\StructureIntake\models\`**」顺序查找模型，换机器可直接通过环境变量指定（可选模型未安装时会自动优雅降级，不影响主流程）：

- 核心模型：`MOLNEXTR_CKPT`、`MOLSCRIBE_CKPT`
- 可选增强：`COMO_CKPT`、`DECIMER_PYTHON` + `DECIMER_MODEL_DIR`、`MOLDET_DOC_ONNX`、`MOLDET_GENERAL_ONNX`（`MOLDET_DISABLE=1` 可强制切纯 OpenCV 回退，`MOLDET_DEVICE=cuda` 可改用 GPU）

## 评测命令

```bash
# 框选评测（--method ink 为旧纯墨迹基准，hybrid 为混合检测器，--rasterize-dpi 150 模拟纯位图页）
python scratch/intake-eval/box_eval.py --method ink
python scratch/intake-eval/box_eval.py --method hybrid
python scratch/intake-eval/box_eval.py --method hybrid --rasterize-dpi 150

# v0.3 专项验证（折线图拒识、多结构反应式截图、差异高亮与 ChemDraw 反应式粘贴往返）
python scratch/intake-eval/eval_features_v03.py

# benchmark 识别率（ACS1996 726 张 v0 图；graph=窗口实际产出，model=MolNexTR 自带 SMILES）
python scratch/intake-eval/bench_recognition.py --variants v0_orig --out scratch/intake-eval/out/bench

# 无头端到端检查（不弹窗口，不碰剪贴板）
python scratch/intake-eval/ui_smoke.py <pdf 或图片>
```

标注（`gt.json`）由 `gt_raw.jsonl` 生成：`python scratch/intake-eval/build_gt.py`。
`gt_raw.jsonl` 里的 `inkpick` 引用当前检测器的框编号，改了检测器后标注可能需要重对。

## 已知限制

- 复杂多栏/折返式全合成路线图（如斜向/弧形箭头、带大括号分步条件）可能需在「反应式」栏内点选左侧框微调反应物/产物归属或手改条件文本。
- 极端双核金属配合物（如 `Rh2` 桨轮）与复杂配位键仍受底层 OCSR 模型表述能力限制。
- 未下载 `MolDetv2` ONNX 权重回退到纯 OpenCV 模式时，极密集带复杂插图的扫描页精确率低于 ONNX 混合模式。
- 深度模式中 `DECIMER` 仅输出 SMILES，偶发在骨架不同时压过单票正确的 2D 图模型（如 `COMO`），此时可在界面直接切到 `候选 2 / 3` 并通过 SVG 差异高亮快速核对后复制。
