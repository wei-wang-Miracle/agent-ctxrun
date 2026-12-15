---
version: "2.0"
name: "agent-ctxrun — Cursor × Tesla Fluid Tactile Design System"
description: >-
  融合 Cursor 的温润奶油非扁平化立体层阶与 AI 工作台语义，以及 Tesla 的 0.33s 流畅缓动、
  通透毛玻璃浮层与碳黑精密座舱质感，为 agent-ctxrun 打造的统一前端视觉与交互设计系统。

colors:
  # Brand & Voltage Accent (Cursor Orange + Tesla Precision)
  primary: "#f54e00"
  primary-hover: "#e04600"
  primary-active: "#d04200"
  primary-soft: "rgba(245, 78, 0, 0.10)"
  on-primary: "#ffffff"

  # Secondary Precision Signal (Tesla Electric Blue — focus rings, links, live sync only)
  accent-blue: "#3e6ae1"
  accent-blue-soft: "rgba(62, 106, 225, 0.12)"

  # Warm Editorial Surfaces (Cursor Canvas + Tactile Layer Steps)
  canvas: "#f7f7f4"
  canvas-soft: "#fafaf7"
  surface-card: "#ffffff"
  surface-raised: "#ffffff"
  surface-strong: "#ecebe4"
  surface-recessed: "#f0efe9"
  surface-frost: "rgba(247, 247, 244, 0.80)"
  surface-frost-card: "rgba(255, 255, 255, 0.84)"

  # Dark Cockpit Surfaces (Tesla Carbon Dark for Inspector & Footer)
  surface-dark: "#171a20"
  surface-dark-elevated: "#1f232b"
  surface-dark-control: "#262b35"
  surface-dark-hover: "#2f3542"
  on-dark: "#f7f7f4"
  on-dark-muted: "#a9aeb8"
  on-dark-subtle: "#7a808d"

  # Hairlines & Tactile Borders
  hairline: "#e6e5e0"
  hairline-soft: "#efeee8"
  hairline-strong: "#cfcdc4"
  hairline-dark: "#2d323d"
  hairline-dark-strong: "#3c4352"

  # Warm Ink & Neutral Text Hierarchy
  ink: "#26251e"
  body: "#4c4a44"
  body-strong: "#26251e"
  muted: "#747167"
  muted-soft: "#9c988e"

  # Signature AI Timeline Pastels (Cursor — scoped strictly to agent stages / badges)
  timeline-thinking: "#dfa88f"
  timeline-thinking-bg: "#f8ebe4"
  timeline-grep: "#9fc9a2"
  timeline-grep-bg: "#eaf4eb"
  timeline-read: "#9fbbe0"
  timeline-read-bg: "#e9f0fa"
  timeline-edit: "#c0a8dd"
  timeline-edit-bg: "#f1ebf9"
  timeline-done: "#c08532"
  timeline-done-bg: "#f7efe1"

  # Semantic Signals
  semantic-success: "#1f8a65"
  semantic-success-bg: "#e9f5f0"
  semantic-success-line: "#b9dfd0"
  semantic-warning: "#b7791f"
  semantic-warning-bg: "#fbf3e4"
  semantic-warning-line: "#ead2a6"
  semantic-error: "#cf2d56"
  semantic-error-bg: "#fcecef"
  semantic-error-line: "#f0c2cd"

elevation:
  level-0: "none"
  level-1: "0 1px 2px rgba(38, 37, 30, 0.04), inset 0 1px 0 rgba(255, 255, 255, 0.85)"
  level-2: "0 1px 2px rgba(38, 37, 30, 0.06), 0 6px 18px -6px rgba(38, 37, 30, 0.09), inset 0 1px 0 rgba(255, 255, 255, 0.92)"
  level-3: "0 2px 6px rgba(38, 37, 30, 0.07), 0 14px 32px -10px rgba(38, 37, 30, 0.14), inset 0 1px 0 rgba(255, 255, 255, 0.95)"
  button-primary: "0 1px 2px rgba(208, 66, 0, 0.28), 0 4px 12px -3px rgba(245, 78, 0, 0.34), inset 0 1px 0 rgba(255, 255, 255, 0.24)"
  button-surface: "0 1px 2px rgba(38, 37, 30, 0.05), inset 0 1px 0 rgba(255, 255, 255, 0.90)"
  dark-card: "0 1px 2px rgba(0, 0, 0, 0.32), 0 8px 20px -10px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.06)"
  inset-well: "inset 0 1px 2px rgba(38, 37, 30, 0.06)"
  focus-ring: "0 0 0 3px rgba(62, 106, 225, 0.24)"
  focus-ring-primary: "0 0 0 3px rgba(245, 78, 0, 0.24)"

motion:
  ease-fluid: "cubic-bezier(0.5, 0, 0, 0.75)"
  ease-out: "cubic-bezier(0.22, 1, 0.36, 1)"
  duration-fluid: "0.33s"
  duration-snappy: "0.22s"
  duration-press: "0.14s"
  blur-glass: "14px"

typography:
  display-lg:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, BlinkMacSystemFont, sans-serif"
    fontSize: 36px
    fontWeight: 400
    lineHeight: 1.2
    letterSpacing: -0.72px
  display-md:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 26px
    fontWeight: 400
    lineHeight: 1.25
    letterSpacing: -0.32px
  title-md:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 18px
    fontWeight: 500
    lineHeight: 1.38
    letterSpacing: -0.18px
  title-sm:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 15px
    fontWeight: 500
    lineHeight: 1.4
    letterSpacing: -0.08px
  body-md:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 15px
    fontWeight: 400
    lineHeight: 1.6
    letterSpacing: 0
  body-sm:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 13.5px
    fontWeight: 400
    lineHeight: 1.5
    letterSpacing: 0
  caption-uppercase:
    fontFamily: "'JetBrains Mono', 'SFMono-Regular', Menlo, ui-monospace, monospace"
    fontSize: 11px
    fontWeight: 500
    lineHeight: 1.4
    letterSpacing: 0.7px
    textTransform: uppercase
  code:
    fontFamily: "'JetBrains Mono', 'Fira Code', Menlo, ui-monospace, monospace"
    fontSize: 13px
    fontWeight: 400
    lineHeight: 1.55
    letterSpacing: 0
  button:
    fontFamily: "'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, sans-serif"
    fontSize: 13.5px
    fontWeight: 500
    lineHeight: 1.0
    letterSpacing: 0

rounded:
  none: 0px
  xs: 4px
  sm: 6px
  md: 8px
  lg: 12px
  xl: 16px
  pill: 9999px

spacing:
  xxs: 4px
  xs: 8px
  sm: 12px
  base: 16px
  md: 20px
  lg: 24px
  xl: 32px
  xxl: 48px
---

# agent-ctxrun 前端设计系统（Cursor × Tesla 融合规范）

## 1. 设计理念与视觉氛围

本设计系统将 **Cursor 的非扁平化温润工作台层次** 与 **Tesla 的流畅精密交互体验** 深度融合，替代原有的纯扁平象牙纸与衬线排版风格，使 `agent-ctxrun` 呈现为一款兼具温度、触感纵深与极速流畅反馈的现代 AI 工程工作台：

1. **温润奶油底床 + 非扁平立体层阶（来自 Cursor 的进化）**
   - 页面基底层采用 Cursor 温润奶油画布（`#f7f7f4`），内嵌功能区采用柔奶油（`#fafaf7`），可交互卡片与输入舱采用纯白抬升表面（`#ffffff`）。
   - 摒弃完全扁平的同色堆叠，通过 **1px 暖色精密描边 + 顶部 1px 物理微高光（`inset 0 1px 0`）+ 轻柔多阶环境投影** 建立清晰的“物理面板纵深”，让按钮、卡片、输入框、代码块和抽屉具备真实可按压的触感（Tactile Surface），同时克制而不油腻。
2. **0.33s 流畅动效与通透毛玻璃浮层（来自 Tesla）**
   - 沿用 Tesla 标志性的 **`0.33s cubic-bezier(0.5, 0, 0, 0.75)`** 黄金缓动曲线与 `0.22s` 轻快微交互，确保所有背景色、边框色、阴影纵深、抽屉滑入和状态切换如丝般顺滑。
   - 顶部导航栏与底部悬浮对话输入舱采用 **半透明毛玻璃浮层**（`backdrop-filter: blur(14px)`），在滚动长对话或浏览市场卡片时保持通透流动的空间感。
   - 右侧内核检查台与市场收尾区采用 **Tesla Carbon Dark（`#171a20`）** 深邃碳黑座舱风，搭配 `#1f232b` 微浮雕暗色卡片与顶部微弱玻璃高光，与左侧亮色奶油画布形成利落的昼夜分区。
3. **单一品牌电压色 + AI 阶段粉彩语义**
   - **Cursor Orange（`#f54e00`）** 为唯一品牌主电压色，专用于核心主 CTA（发送、登录主按钮、发布技能、确认主操作）与品牌标记，克制使用以保持高级感。
   - **Tesla Electric Blue（`#3e6ae1`）** 仅作为精密交互辅助信号（键盘聚焦环、链接悬停高亮、正在同步提示），绝不与橙色按钮同屏竞艳。
   - **Cursor AI 阶段粉彩五色**（Thinking 蜜桃 `#dfa88f`、Grep 薄荷 `#9fc9a2`、Read 雾蓝 `#9fbbe0`、Edit 薰衣草 `#c0a8dd`、Done 暖金 `#c08532`）专用于 Agent 执行时间线、执行阶段标签、HTTP 方法徽章与检查台状态语义。

---

## 2. 色彩系统与角色规范

### 2.1 品牌与交互信号色

| Token | 色值 | 角色与使用边界 |
|---|---|---|
| `--primary` | `#f54e00` | Cursor Orange 主电压色：发送键、核心 CTA、品牌徽标、关键激活指示 |
| `--primary-hover` | `#e04600` | 主 CTA 悬停态 |
| `--primary-active` | `#d04200` | 主 CTA 按压态 |
| `--accent-blue` | `#3e6ae1` | Tesla Electric Blue：键盘焦点环、文本链接激活、运行中精密脉冲 |

### 2.2 亮色非扁平表面层阶（Surface Ladder）

| 层级 | Token | 色值 | 用途 |
|---|---|---|---|
| Level 0 底层画布 | `--canvas` | `#f7f7f4` | 主页面底床、登录页、工作台画布 |
| Level 1 柔奶油窗格 | `--canvas-soft` | `#fafaf7` | 侧边栏、代码块内腔、文件树面板 |
| Level 1.5 内凹槽位 | `--surface-recessed` | `#f0efe9` | 分段控件轨道、输入框微凹态、次级芯片底色 |
| Level 2 立体纯白卡片 | `--surface-card` | `#ffffff` | 技能卡片、建议卡片、用户气泡、Composer 输入舱、表单面板 |
| Level 2.5 强调中性面 | `--surface-strong` | `#ecebe4` | 胶囊悬停面、选中行背景、标签芯片底色 |
| Level 3 悬浮毛玻璃 | `--surface-frost` | `rgba(247, 247, 244, 0.80)` | 顶栏与滚动过渡层（配 `blur(14px)`） |

### 2.3 暗色精密座舱表面（Inspector & Footer）

| Token | 色值 | 用途 |
|---|---|---|
| `--surface-dark` | `#171a20` | 右侧内核检查台底色、收尾页脚 |
| `--surface-dark-elevated` | `#1f232b` | 检查台内立体 `trace-card` |
| `--surface-dark-control` | `#262b35` | 暗色按钮、暗色标签芯片 |
| `--hairline-dark` | `#2d323d` | 暗色模块 1px 细线分隔 |
| `--on-dark` | `#f7f7f4` | 暗色区主文本与数值 |
| `--on-dark-muted` | `#a9aeb8` | 暗色区次级描述与代码摘要 |
| `--on-dark-subtle` | `#7a808d` | 暗色区字段标签与空状态提示 |

### 2.4 文字与边界细线

| Token | 色值 | 用途 |
|---|---|---|
| `--ink` | `#26251e` | 主标题、正文强调、深色次级主按钮（暖近黑，非死黑） |
| `--body` | `#4c4a44` | 常规正文与说明文字（对比度 > 7:1） |
| `--muted` | `#747167` | 辅助信息、时间戳、副标题（对比度 >= 4.5:1） |
| `--muted-soft` | `#9c988e` | 占位符与禁用文字 |
| `--hairline` | `#e6e5e0` | 默认 1px 分隔线与卡片边框 |
| `--hairline-strong` | `#cfcdc4` | 悬停边框、输入舱外框、强调描边 |

### 2.5 AI 执行时间线粉彩与语义色

| 语义 | 主色 | 柔底色 | 用途 |
|---|---|---|---|
| Thinking / Paused | `#dfa88f` | `#f8ebe4` | 思考中、等待确认、暂停阶段 |
| Grep / GET | `#9fc9a2` | `#eaf4eb` | 检索阶段、只读查询方法 |
| Read / Running | `#9fbbe0` | `#e9f0fa` | 读取上下文、活跃工具执行 |
| Edit / Write | `#c0a8dd` | `#f1ebf9` | 编辑/写操作、POST/PUT/PATCH 标记 |
| Done / Verified | `#c08532` | `#f7efe1` | 完结归档、版本发布态 |
| Success | `#1f8a65` | `#e9f5f0` | 核验通过、Worker 在线、成功提示 |
| Error | `#cf2d56` | `#fcecef` | 执行失败、拒绝/删除、错误横幅 |

---

## 3. 排版规范

### 3.1 字体栈
- **UI & 阅读主字体**：`'Inter', 'PingFang SC', 'Noto Sans SC', -apple-system, BlinkMacSystemFont, sans-serif`
  - 全面转向现代精密无衬线体系（移除旧版衬线体混排），兼顾 Cursor 的杂志级呼吸感与 Tesla 的工程化清晰度。
- **代码与元数据等宽字体**：`'JetBrains Mono', 'Fira Code', Menlo, ui-monospace, monospace`
  - 覆盖所有代码块、行内代码、执行 ID、时间线标签、HTTP Method、SHA 摘要与数值统计（启用 `font-variant-numeric: tabular-nums` 防止数字跳动）。

### 3.2 字号与字重克制原则
- **克制字重**：大标题保持 `400`–`500` 配合微负字距（`-0.02em` ~ `-0.01em`），呈现冷静自信的杂志/展厅气质；常规正文 `400`；控件与卡片标题 `500`–`600`，避免沉重的 `700+` 堆砌。
- **统一阅读节奏**：工作台正文 `15px / 1.65`，界面控件 `13.5px`，等宽徽章与元数据 `11px` 大写并加 `0.06em` 字距。

---

## 4. 非扁平立体深度与动效规范

### 4.1 立体层阶（Tactile Elevation）
拒绝扁平死板，也拒绝高饱和厚重投影；采用「精细描边 + 顶部 1px 高光 + 双层柔和阴影」：
- **静态立体卡片（Level 2）**：白底 + `1px solid var(--hairline)` + 顶部 `inset 0 1px 0 rgba(255,255,255,0.92)` + 贴底接触影与柔散环境影。
- **悬停抬升（Level 3）**：边框过渡至 `--hairline-strong`，`translateY(-1.5px)` 轻盈上浮，阴影平滑延展。
- **按压回弹（Press Feedback）**：`:active` 时 `scale(0.985)` 与阴影收敛，形成真实按键阻尼感。
- **内凹控件（Inset Well）**：输入框与分段轨道使用极轻内阴影 `inset 0 1px 2px rgba(38, 37, 30, 0.05)`，与凸起按钮形成明确凹凸对比。

### 4.2 流畅动效（Tesla Motion + Modern Web Guidance）
- **标准时长与曲线**：颜色/边框/阴影切换统一 `0.33s cubic-bezier(0.5, 0, 0, 0.75)`；位移与微缩放使用 `0.22s cubic-bezier(0.22, 1, 0.36, 1)`，仅动画合成器属性（`transform` / `opacity`）与视觉色值。
- **离散弹层入场**：`<dialog>` 抽屉使用 `@starting-style` + `transition-behavior: allow-discrete` 实现顺滑侧滑与遮罩淡入。
- **无障碍与减弱动效**：所有位移动效、脉冲与侧滑动画默认在 `@media (prefers-reduced-motion: no-preference)` 下启用；在减弱动效模式下保留颜色/边框的清晰状态切换且保证元素终态完全可见。

---

## 5. 核心组件设计规范

### 5.1 毛玻璃悬浮顶栏（Topbar）
- 高度 `56px`，采用 `var(--surface-frost)` + `backdrop-filter: blur(14px)`，底部 `1px solid var(--hairline)` + 极轻底影。
- 品牌徽标采用 Cursor Orange 微立体方徽（`8px` 圆角 + 顶部微高光）；导航项采用立体胶囊按钮（`height: 30px`，圆角 `9999px`），激活态采用纯白抬升胶囊或碳黑高对比态，过渡流畅。

### 5.2 按钮体系（Tactile Controls）
- **Primary CTA（Cursor Orange）**：高度 `36px`（登录页 `40px`），圆角 `8px`，填充 `#f54e00` 配专属橙色微光投影与顶部高光，仅在每屏主操作使用。
- **Carbon Primary（工作台高频主操作）**：如侧边栏「新建任务」，填充 `#26251e` 暖碳黑配顶部微光，高频不刺眼，悬停柔滑过渡至 `#171a20` 或带橙色微点睛。
- **Surface Secondary（立体白按钮）**：纯白底 + `1px solid var(--hairline)` + `button-surface` 阴影，悬停边框加深并微抬。
- **紧凑操作按钮（`28px`–`30px`）**：统一 `6px`–`8px` 圆角、清晰 hover/active/focus-visible 四态。

### 5.3 常驻底部输入舱（Composer）
- 融合 Tesla 底部常驻对话条与 Cursor 悬浮输入窗格：纯白微立体圆角舱体（`14px` 圆角），底部柔奶油渐变护罩防止内容硬截断；聚焦时外框平滑转为暖橙/电光蓝聚焦环，顶部带柔和立体浮升。
- 工具芯片栏（`.tool-chip-bar`）采用胶囊芯片，选中时呈现立体深色或橙色指示点。

### 5.4 右侧碳黑精密检查台（Inspector）
- 底色 `#171a20`，内部 `trace-card` 采用 `#1f232b` + `10px` 圆角 + `dark-card` 顶部玻璃高光线，信息密度高而视觉通透。
- 预算进度条采用微发光橙/蓝梯度填充，状态徽章使用清晰的粉彩/语义指示点。

### 5.5 卡片与列表（Skill Hub / Tool Hub，承载于 Capability Hub 体系）
- Skill Hub 与 Tool Hub 前端视图统一对接底层 `Capability Hub` 服务（`services/capability-hub`），保持独立工作区导航与视觉规范一致。
- Skill 卡片采用纯白非扁平抬升卡片（`12px` 圆角，`22px` 内边距），悬停轻盈上浮 `2px` 并点亮顶部边框高光；底部元数据条用 `1px` 细线分隔。
- Tool Hub 列表项与详情卡片升级为白底微立体面板，HTTP Method 徽章按读写语义映射 Cursor 粉彩（`GET` 薄荷、`POST/PUT/PATCH` 薰衣草、`DELETE` 玫瑰红），写确认横幅（`.confirm-banner`）采用暖金微浮雕警示卡片。

### 5.6 原生浏览器 UI 主题化
- 根元素设置 `color-scheme: light` 与 `accent-color: var(--primary)`。
- 选中文本 `::selection` 采用柔橙底色（`rgba(245, 78, 0, 0.16)`）配暖墨黑文字。
- 滚动条使用 `scrollbar-color` 统一暖灰/暗碳配色，保持默认原生宽度不缩窄点击热区。

---

## 6. Do's and Don'ts

### Do
- 使用奶油画布（`#f7f7f4`）托起纯白立体卡片（`#ffffff`），用微高光与轻环境影塑造自然非扁平层次。
- 对交互态统一应用 `0.33s cubic-bezier(0.5, 0, 0, 0.75)` 的流畅过渡，保证悬停、按压、聚焦四态完整且可区分。
- 将 Cursor Orange（`#f54e00`）克制留给核心主 CTA 与品牌锚点；将粉彩五色限定在执行时间线与方法/状态标签内。
- 所有代码、ID、数值指标统一使用 `JetBrains Mono` 与 `tabular-nums`。

### Don't
- 不要回退到纯扁平同色无层次界面，也不要使用生硬的大黑影或霓虹渐变。
- 不要在常规按钮、标题和正文上滥用衬线体或 `700+` 超粗字重。
- 不要让 Cursor Orange 与 Electric Blue 作为同等权重的主按钮并排竞争。
- 不要破坏键盘 `:focus-visible` 焦点环或忽略 `prefers-reduced-motion` 用户偏好。
