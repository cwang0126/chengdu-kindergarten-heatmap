# 成都市2026年幼儿园报名地图

在高德地图上可视化成都市公办幼儿园的报名人数与中签率，覆盖全市 23 个区、约 2,500 所幼儿园。

## 获取项目

```bash
git clone <仓库地址>
cd chengdu-kingdergarten-heatmap
```

随后在项目根目录创建 `.env` 文件（可参照 `.env.sample`），填入两个高德开放平台的 Key：

```env
AMAP_API_KEY="<Web 端 JS API Key，前端使用>"
AMAP_REST_KEY="<Web 服务 Key，数据脚本使用>"
```

> Web 端 JS Key 需要在高德控制台把 `http://127.0.0.1:5173` 加入 Referer 白名单。

## 启动项目

需要本地已安装 **Node 18+**（用于前端）和 **Python 3.9+**（用于数据脚本，仅在需要更新数据时使用）。

```bash
npm install      # 首次运行
npm run dev      # 打开 http://127.0.0.1:5173
```

如需打包预览：

```bash
npm run build && npm run preview
```

前端只读取 `data/latest.json` 一个文件，启动后即可看到地图。

## 添加新数据

数据更新只涉及两类输入，都放在 `data/source/` 目录下。

### 1. 更新幼儿园名单（教育局发布新版 Excel 时）

把新的 Excel 覆盖到：

```
data/source/2026年成都幼儿园名单.xlsx
```

然后依次执行：

```bash
python3 pipeline/parse_excel.py        # 解析 Excel
python3 pipeline/geocode_schools.py    # 给新增地址做地理编码
python3 pipeline/merge_snapshot.py     # 重新生成 data/latest.json
```

### 2. 新增某个区的报名 / 中签率截图

把新截图（`.jpg` 或 `.png`）放进 `data/source/` 目录，例如：

```
data/source/2026锦江区幼儿园报名.png
```

随后在 Cursor 中附上这张图片，告诉 AI 类似 _"OCR 这张图并更新数据"_ 或 _"导入新截图"_，并说明是哪个区的截图。AI 会自动识别表格、写入 `data/snapshots/<区>.json`，并重新生成前端使用的 `data/latest.json`。

> 如果某个学校的位置被标错了，可以直接修改 `data/geocodes.json` 中对应条目，并把 `source` 改为 `"manual"`，之后再跑脚本时就不会被覆盖。
