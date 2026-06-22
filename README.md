# 📋 标准过期查询工具 (csres-checker)

自动查询国家标准（GB、GB/T、ISO、ASTM 等）的现行状态 —— 上传 Excel，自动标注哪些标准已过期/废止/被替代。

**数据来源**：[工标网 (www.csres.com)](http://www.csres.com/)，自动回退到 [spc.org.cn](http://www.spc.org.cn/) 和 [全国标准信息公共服务平台 (std.samr.gov.cn)](https://std.samr.gov.cn/)。

## ✨ 功能

- 📤 **Excel 上传** — 支持 .xlsx / .xls，自动识别"标准编号"列
- 🔍 **批量查询** — 自动查询每条标准的发布日期、实施日期、当前状态
- 🔄 **三源回退** — 主数据源 csres.com，失败自动回退 spc.org.cn → samr.gov.cn
- 🎨 **颜色标注** — 红色=已废止/被替代，绿色=现行有效，黄色=状态未知
- 📊 **实时进度** — SSE 推送查询进度，边查边看结果
- 📥 **结果下载** — 下载标注后的 Excel，含替代标准详情

## 🚀 快速开始

### 前提条件

- Python 3.9+
- （可选）工标网 (csres.com) 免费账号 —— 注册后每天可浏览 200 页

### 本地运行

```bash
# 1. 克隆仓库
git clone https://github.com/YOUR_USERNAME/csres-checker.git
cd csres-checker

# 2. 安装依赖
pip install -r requirements.txt

# 3. 启动服务
python app.py
# 或直接用启动脚本:
#   macOS/Linux:  bash start.sh
#   Windows:      start.bat
```

打开浏览器访问 **http://localhost:8090**，上传 Excel 文件即可开始查询。

## 🔑 配置 csres.com Cookie

csres.com（工标网）免费注册后可浏览 200 页/天。不配置 Cookie 也能使用（会自动回退到其他免费数据源），但配置后查询更稳定。

### 方法 1：Web 界面配置（推荐）

启动服务后，点击页面顶部的 **⚙️ Cookie 设置** 按钮，粘贴 Cookie 即可。

### 方法 2：环境变量（推荐用于部署）

```bash
export CSRES_COOKIE="JSESSIONID=你的SESSIONID; cCount2026621=1; source=www.csres.com"
python app.py
```

### 方法 3：文件配置

在项目根目录创建 `csres_cookies.txt`，将 Cookie 粘贴进去：

```
JSESSIONID=你的SESSIONID; cCount2026621=1; source=www.csres.com
```

### 如何获取 Cookie？

1. 打开 [csres.com](http://www.csres.com/)，免费注册并登录
2. 按 `F12` 打开浏览器开发者工具
3. 进入 **Application**（应用程序）→ **Cookies** → `www.csres.com`
4. 复制 `JSESSIONID` 的值
5. 完整的 Cookie 格式：`JSESSIONID=你的值; cCount2026621=1; source=www.csres.com`

## 📋 Excel 文件格式要求

上传的 Excel 文件需包含以下列（自动识别）：

| 列名 | 必填 | 说明 |
|------|------|------|
| 标准编号 | ✅ | 如 `GB/T 1.1-2020`、`ISO 9001:2015` |

支持的标准前缀：`GB`、`GB/T`、`GBZ`、`ISO`、`ASTM`、`IEC`、`EN`、`DIN`、`JIS`、`BS`、`NF` 等。

## 📊 查询结果说明

| 状态 | 含义 | 颜色标注 |
|------|------|----------|
| 现行有效 | 标准仍在有效期 | 🟢 绿色 |
| 即将实施 | 标准即将生效 | 🟢 绿色 |
| 已废止 | 标准已作废 | 🔴 红色 |
| 已被替代 | 有新标准替代 | 🔴 红色 |
| 已过期 | 标准已过期 | 🔴 红色 |
| 查询失败 | 未能查到结果 | 🟡 黄色 |

结果 Excel 会额外附加以下列：发布日期、实施日期、标准状态、替代标准编号/名称/日期、查询备注。

## 🛠 技术栈

- **后端**：Python 3.9+ / Flask
- **Excel 处理**：openpyxl
- **网页抓取**：requests + BeautifulSoup4 + lxml
- **前端**：原生 HTML/CSS/JS（无框架依赖）
- **实时推送**：Server-Sent Events (SSE)

## 📁 项目结构

```
csres-checker/
├── app.py                  # Flask 主应用
├── csres_query.py          # csres.com 查询模块
├── spc_query.py            # spc.org.cn 备用查询
├── samr_query.py           # samr.gov.cn 备用查询（官方）
├── requirements.txt        # Python 依赖
├── start.sh / start.bat    # 启动脚本
├── csres_cookies.example.txt  # Cookie 配置示例
├── templates/
│   └── index.html          # 单页 Web UI
└── uploads/                # 上传和结果文件（自动创建）
```

## ⚠️ 免责声明

- 本工具数据来源于公开网站，查询结果仅供参考
- 正式场合请以标准化主管部门的官方公告为准
- 请遵守各数据源网站的使用条款
- 不要使用他人的 csres.com 账号，请自行注册

## 📄 License

MIT License
