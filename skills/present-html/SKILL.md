---
name: present-html
description: >-
  将多阶段科研或生信分析项目的归档结果（PROJECT_MAP.md、各阶段 README.md 与核心统计原图）转化为外行看得懂、同行信得过、零交互依赖、可一键打印为 PDF 的静态 HTML 演示稿（黄金三段式 + Base64 WebP 纯白画框原图 + 自动化自检）。当用户要求生成科研汇报 HTML、演示稿、阶段总结页或调用 present-html 时触发。
---

# 证据驱动、外行可读的科研静态 HTML 演示稿输出规范（Present HTML Playbook）

> **用途定位**：本技能既是 `lrw-bio-orchestrator` 全流程收官的 **最终呈现（Present）** 标准，也可独立调用，用于将任何科研/生信项目的归档产出（`PROJECT_MAP.md`、各阶段 `README.md`、核心统计原图），转化为**外行看得懂、同行信得过、零交互依赖、可一键打印为 PDF** 的静态 HTML 演示文稿（Presentation）。

---

## 一、核心原则

| 模式 | 常见误区 / 缺陷 | 读者真实痛点 | 硬准则 |
| :--- | :--- | :--- | :--- |
| **反模式 A（纯科普卡片版）** | 只写结论摘要和手绘概念图，不放一手统计原图 | “后面的证据太少，分析结果完全看不到” | **必须直接展示真实高清科研原图**，拒绝空口说结论 |
| **反模式 B（裸图例翻译版）** | 放了真实原图，但图注只解释颜色、横纵轴和图例 | “看懂图例了，但不知道这图是用什么分析、做了什么工作算出来的” | **先讲“怎么算的”，再看图，最后讲“图里证明了什么”** |
| **反模式 C（强行生活比喻版）** | 用“大厨/厨房/做菜/擂台/吵架/苹果和梨”等生活比喻或拟人化表达替代真实概念 | “奇怪比喻反而让人更糊涂，看不懂实际在测什么” | **朴实直白描述，禁用牵强比喻**：直接用通俗但准确的语言讲清研究对象、比较两组、计算指标与排除的混杂因素 |
| **标准模式（黄金三段式）** | 每页核心结果由 **方法前置卡 + 真实原图 + 逐面板读图导览** 闭环组成 | 外行看懂来龙去脉，同行看清数据、对照、样本量与防泄露逻辑 | **每张实证页必须严格执行三段式结构，且语言朴实直白，缺一不可** |

---

## 二、单页实证幻灯片的“黄金三段式”结构

每一页展示科研分析结果的 Slide，必须按以下自上而下的顺序组织：

### 第 1 段：这张图是怎么做出来的？（方法与工作量前置卡）
**置于大图上方**，用左侧彩色竖条高亮，分成 2–4 个要点，用大白话交代清楚以下 4 件事：
1. **数据从哪来 & 规模多大**：原始队列/数据库编号、样本数（如核心正集 vs 对照集、轨道数、批次规模）、是否剔除污染数据及清洗口径；
2. **具体做了什么分析/实验**：用通俗人话解释算法与流程（例如：“对裸序列发起 N 次无先验推理”、“对每条序列跑 200 次二核苷酸洗牌对照”、“剔除启动子后仅在纯基因体内部重算”）；
3. **为什么要这样设对照/防作弊**：点明关键方法学设计意图（如簇级分组防近邻泄露、奇偶染色体硬切分、置换检验验零、协变量精确匹配、多步法证剥离）；
4. **面板对应锚点**：在每条方法标题末尾括号注明 `（对应图 a）`、`（对应图 b–c）`，让读者立刻建立“分析动作 ↔ 子图面板”的映射。

### 第 2 段：一手高清科研原图（纯白画框全宽呈现）
- 直接内嵌真实的出版级统计图（热图、森林图、雨云图、散点图、消融折线图、法证归因图等）；
- 必须包裹在**纯白底色圆角画框**（`background: #ffffff; padding: 0.75rem; border-radius: 0.85rem;`）中，确保在深色模式和浅色模式下图像与坐标轴文字都清晰、不发灰、不反色。

### 第 3 段：怎么看懂图中的结果与结论（30 秒逐面板导览）
**置于大图下方**，按 `图 a`、`图 b`、`图 c`… 逐一拆解，做到：
1. **指路（眼睛先看哪里）**：直接引导视觉焦点（如“盯住中段红框列 `0/35`”、“看左上最高的异常红柱”、“看三段底色里的跃升折点”）；
2. **给硬数字**：直接落出关键统计量、效应量、置信区间或代表基因名（斜体）；
3. **下结论**：一句话收束这张图最终**证实了什么**、**证伪了什么**，以及它如何引出下一页的工作。

---

## 三、整篇演示稿的标准叙事骨架（页数按实际内容弹性展开，通常 10–14 页起，内容丰富时可继续增加）

> **原则**：**宁多一页讲清，不把多张大图硬塞一页**。10–14 页只是常见中型项目的参考基线；多阶段、多组学或证据链丰富的项目可自然扩展到 15–30+ 页，只要保持下面这套“导读 → 背景与设计 → 实证主战场 → 总结与下一步”的叙事顺序即可。

| 页码定位 | 模块名称 | 必须包含的内容要素 |
| :--- | :--- | :--- |
| **Slide 01** | 封面与全篇导读 | 一句话通俗主标题 + 副标题说明“方法/原图/解读全配套” + 4 个核心 KPI 数字卡 + 6 格全篇页面导航目录 |
| **Slide 02** | 研究背景说明 + 术语速查表 | 用朴实直白的话直接说明研究对象、生物学问题和基本原理（**禁用生活类比、拟人化或奇怪比喻**）+ 1 张清爽原创概念 SVG 流程图 + **页底“专业术语速查表”**（把后文高频指标如 `AUROC`、`Cliff's δ`、`BH-FDR q`、交叉验证、关键生物标记各用半句话直接解释清楚） |
| **Slide 03** | 对照设计与研究全景路线图 | 直接讲清“为什么这样选样本和对照组、排除了哪些混杂因素”+ 核心科学问题列表 + 1 张全项目分阶段分析路线图 SVG（标明每个阶段对应后面哪几张证据图） |
| **Slides 04–(N-1)** | 一手实证主战场（每页 1 张核心原图） | 全部严格套用**黄金三段式（方法前置卡 → 高清原图 → 逐面板解读与结论）**；推荐叙事顺序：**1. 底座与核心谜题发现 → 2. 主线机制正向证据 → 3. 反混杂与稳健性检验 → 4. 自我挑刺/阴性证伪/法证纠偏（最能建立公信力） → 5. 全景综合定量成绩单与终极总图谱** |
| **Slide N** | 终极总结与下一步蓝图 | **“如果只记 4 句话”核心精华卡** + **诚实边界（3 条，绝不夸大因果）** + **最具性价比的下一步实验/落地路线（3 条）** |

---

## 四、技术实现与排版硬规范（静态、零交互、离线便携）

### 1. 零交互与打印友好
- **严禁自定义交互 JS**：不写任何 `<script>` 业务代码、不写 `onclick`、不设折叠抽屉或需要点击切换的 Tab，确保所有内容一次展开、顺序阅读无隐藏；
- **原生 PDF 打印支持**：每页使用独立 `.slide-card`，CSS 中声明：
  ```css
  @media print {
    .slide-card { break-inside: avoid; page-break-inside: avoid; margin-bottom: 1.5rem; }
  }
  ```

### 2. 高清图片无损离线内嵌（Base64 WebP）
- 不要用本地相对路径或 `file://` 引用图片（跨设备发送或沙箱预览极易裂图）；
- 使用 Python (`Pillow`) 将 300 DPI PNG 原图等比限宽至 `max_w=2200`、转为 `WEBP (quality=92, method=4)` 后以 `data:image/webp;base64,...` 内嵌进 HTML：
  - 多张双栏 300 DPI 大图压缩内嵌后通常仅约 **4 MB**，细节清晰、加载快、断网也能直接双击浏览。

### 3. 排版细节与防穿帮自动化自检
生成 HTML 后必须通过脚本跑以下 **4 条硬断言**：
1. **零裸 Markdown 语法**：`assert "`" not in html`（所有代码/指标/数据集名统一用 `<span class="chip">...</span>` 等宽胶囊渲染）；
2. **零裸 LaTeX 语法**：`assert "$" not in html`（所有数学公式统一用原生 HTML：`&times;`、`<sup>&minus;15</sup>`、`&ge;`、`&minus;`、`<em>q</em>`、`<em>斜体基因名</em>`）；
3. **零意外交互脚本**：`assert "onclick" not in html.lower()`（且确认无 `<script>` 业务代码）；
4. **双副本主题兼容**：
   - **环境内嵌预览版（Artifact）**：仅使用宿主注入的语义 CSS 变量（`var(--background)`, `var(--card)`, `var(--foreground)`, `var(--muted-foreground)`, `var(--border)`, `var(--primary)`, `var(--chart-1..4)`, `var(--success)`, `var(--warning)`, `var(--error)`），不写 `:root` 覆写，自适应亮/暗主题；
   - **独立便携离线版（`docs/*.html`）**：在 `<head>` 中注入一套高对比度浅色 `:root` 变量与中文字体栈回退，确保脱离平台后在 Chrome/Safari/Edge 双击打开同样清晰。

---

## 五、单页实证幻灯片标准 HTML 骨架

```html
<section class="slide-card bg-[var(--card)] border border-[var(--border)] p-6 sm:p-10 shadow-sm space-y-5">
  <!-- 页眉：阶段标签 + 页码 -->
  <div class="flex flex-wrap items-center justify-between gap-2 pb-4 border-b border-[var(--border)] text-xs text-[var(--muted-foreground)]">
    <span class="font-semibold uppercase tracking-wider text-[var(--primary)]">阶段编号 · 证据图 X：本页分析主题</span>
    <span class="badge-mono font-mono">SLIDE XX / NN</span>
  </div>

  <!-- 一句话结论型大标题 -->
  <h2 class="text-xl sm:text-2xl font-bold text-[var(--foreground)]">结论式标题：直接点明这一步发现了什么</h2>

  <!-- 第 1 段：方法与工作量前置卡 -->
  <div class="rounded-xl border-l-4 border-[var(--primary)] border border-[var(--border)] bg-[var(--background)] p-4 sm:p-5 space-y-2.5 text-xs leading-relaxed">
    <div class="font-bold text-sm text-[var(--primary)]">这张图是怎么做出来的？（数据来源 + 核心分析方法）</div>
    <div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-[var(--muted-foreground)]">
      <div><strong class="text-[var(--foreground)]">1. 数据与清洗（对应图 a）</strong>：具体数据源、样本量、坐标窗口、清洗动作。</div>
      <div><strong class="text-[var(--foreground)]">2. 算法与防泄露对照（对应图 b–c）</strong>：具体统计检验/模型、对照匹配逻辑、置换/交叉验证口径。</div>
    </div>
  </div>

  <!-- 第 2 段：纯白画框高清原图 -->
  <div class="fig-frame">
    <img src="data:image/webp;base64,..." alt="具体图像内容描述" />
  </div>

  <!-- 第 3 段：30 秒逐面板解读与结论 -->
  <div class="rounded-xl border border-[var(--border)] bg-[var(--background)] p-4 sm:p-5 space-y-2.5">
    <div class="text-xs font-bold uppercase tracking-wider text-[var(--success)]">怎么看懂图中的结果与结论（逐面板解读）</div>
    <div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs leading-relaxed">
      <div class="p-3 rounded-lg bg-[var(--card)] border border-[var(--border)]">
        <strong class="text-[var(--foreground)]">图 a</strong>：先看哪里 + 精确数字/基因名 + 证实或证伪了什么。
      </div>
      <div class="p-3 rounded-lg bg-[var(--card)] border border-[var(--border)]">
        <strong class="text-[var(--foreground)]">图 b</strong>：先看哪里 + 精确数字/基因名 + 引出下一步什么工作。
      </div>
    </div>
  </div>
</section>
```

---

## 六、项目收官直接复用的 Prompt 模板

> 请按 `present-html` 技能规范，结合当前项目的 `PROJECT_MAP.md`、各阶段 `README.md` 与核心统计原图，生成一份**外行也能看懂、无交互功能的静态 HTML 演示稿**：
> 1. 开篇包含封面 KPI、朴实直白的研究背景说明（**禁用生活比喻或拟人化表达**）+ 术语速查表、对照设计与全景路线图；
> 2. 将本项目核心高清统计原图以 Base64 WebP 嵌入纯白画框中；
> 3. **每张原图页严格采用“黄金三段式”**：图上方先用朴实语言讲清**用了什么数据、跑了什么分析/对照/质控工作（对应到各子面板）**，中间放真实高清原图，图下方配**30 秒逐面板看图指南与核心结论**；
> 4. 页数按实际内容弹性展开（宁多一页讲清，不把多张大图硬塞一页），如实呈现阴性证伪与自我纠偏证据，结尾给出 4 句核心精华、诚实边界与下一步建议，并通过零裸反引号 / 零裸 LaTeX / 零交互脚本自检，同时输出内嵌预览版与离线便携版。
