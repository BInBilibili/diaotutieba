# 贴吧帖子存档

## 分支结构

| 分支 | 内容 |
|---|---|
| **main** | 爬虫代码 + GitHub Actions 工作流 |
| **data** | 帖子数据（`scraped_data/`） |

## 自动抓取

GitHub → Actions → **贴吧爬虫** → Run workflow
（验证通过后可放开 `.github/workflows/scrape.yml` 里的 schedule 定时）

## 数据

数据在 `data` 分支：`git clone -b data <仓库地址>`

字段与使用方式见代码仓库里的 `帖子数据使用文档.md`（本地项目目录）。
