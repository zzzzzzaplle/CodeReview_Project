# 供自己阅读
####  开启

```bash
conda activate bosshunter
bosshunter web
```
####  关闭
Ctrl + C

## 在执行这条conda之前，我做了什么？

### 1. 创建独立的 Python 环境

conda create -n bosshunter python=3.11 pip -y

### 2. 安装前端依赖

npm.cmd --prefix src/bosshunter/web/frontend ci
npm 根据 package-lock.json 下载项目所需的前端依赖，例如 React、Vite 等，保存在：
BossHunter\src\bosshunter\web\frontend\node_modules\

### 3. 编译前端代码

npm.cmd --prefix src/bosshunter/web/frontend run build

将前端的 TypeScript、React 等源码编译为浏览器可以直接加载的 HTML、CSS 和 JavaScript 文件。
构建结果保存在：

BossHunter\src\bosshunter\web\frontend\dist\

以后启动项目时，Python 后端可以直接提供这些文件。

### 4. 安装 Python 后端及依赖

python -m pip install -e .

这条命令读取项目的 pyproject.toml，安装 BossHunter 及其所需的第三方库，例如：
- anthropic：调用 AI 模型。
- bottle：提供 Web 服务。
- httpx：发送 HTTP 请求。
- patchright：浏览器自动化。
- openpyxl：处理 Excel 文件。

这些依赖保存在 Conda 环境的 Lib\site-packages 目录下。

其中 -e 表示可编辑安装，允许 Python 直接使用项目目录中的源码。


### 5. 重新安装项目本身

python -m pip install . --force-reinstall --no-deps


| 参数 | 含义 |
|---|---|
| . | 安装当前目录下的项目 |
| --force-reinstall | 强制重新安装项目 |
| --no-deps | 跳过依赖安装，复用已有依赖 |


#### 原因是因为之前安装后项目无法正常运行
##### 第一次安装
python -m pip install -e .
你实际上完成了两件事：
1. 安装 BossHunter 所需的第三方依赖。
2. 建立一个指向本地 BossHunter 源码目录的路径引用。

第一件事成功了，第二件事生成的路径引用却因为中文编码问题无法被 Python 正确读取。
所以启动时出现：

ModuleNotFoundError: No module named 'bosshunter.main'

##### 第二次安装

python -m pip install . --force-reinstall --no-deps
这次改变了安装方式，直接将 BossHunter 的程序代码复制到 Python 环境中，避免通过之前有问题的路径引用寻找源码。
由于第三方依赖已经安装过，所以添加了 --no-deps，跳过重复安装依赖。
