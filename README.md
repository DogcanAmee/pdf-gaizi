# <img src="docs/images/app-icon.png" width="44" height="44" alt=""> PDF改字

在 Mac 上直接改 PDF 里已有的文字，沿用原字体，改好后另存一份。

PDF Rewrite is a local PDF editor for Apple silicon Macs. It edits existing text in its original font and saves the result as a separate PDF.

![PDF改字 0.7.1 在合成物料清单里选中文字、输入新文字并检查能否写入](docs/images/edit-text.png)

## 能做什么

- **改字**：点选 PDF 里已有的文字，在原来的位置用原字体修改。
- **查找替换**：找出整份 PDF 里的同一个词，勾选要换的地方。
- **加字**：在页面空白处加字，沿用附近文字的字体和字号。
- **签名**：用鼠标或触控板手写签名，或放入签名图片。
- **填表**：填写 PDF 自带的文字框、勾选框和下拉框。
- **页面管理**：调整页序、旋转、删除、插入、合并或拆分页面。

<details>
<summary>查看查找替换截图</summary>

![查找替换列出匹配的位置，可逐项勾选](docs/images/find-replace.png)

</details>

## 下载安装

1. 到 [Releases 最新版](https://github.com/DogcanAmee/pdf-gaizi/releases/latest) 下载文件名以 `-arm64.zip` 结尾的安装包。**只支持 Apple 芯片的 Mac（M1 及以后）。**
2. 双击解压，把「PDF改字」拖到「应用程序」文件夹，再从那里打开。
3. 安装包用的是临时签名（ad-hoc），首次打开时 macOS 可能会拦截。遇到提示时，到「系统设置 → 隐私与安全性」，在「PDF改字」的提示旁点「仍要打开」，按提示确认。

## 怎么用

1. **打开**：点「打开 PDF」，或把 PDF 拖进窗口。
2. **修改**：点页面上要改的文字，在右边输入新文字，再点「预览」看前后对比。其他操作可从右边切换工具。
3. **保存**：改字时点「写入并保存」。使用其他工具后点「保存全部修改」。新文件默认保存在原件旁边，文件名加上 `_edited`，原件会保留。

## 隐私

PDF 在你的 Mac 上处理，不会上传。没保存的修改也只留在本机，可在下次打开软件时继续。

## 已知限制

扫描件里的字如果只是图片，就点不到。改字时，如果 PDF 和电脑上的原字体都没有要写的字，软件会提示缺字。

[v0.7.1 发布说明](https://github.com/DogcanAmee/pdf-gaizi/releases/tag/v0.7.1) 还列出了这三种情况：

- 和 `$` 在同一格的金额，有些仍会提示放不下。
- 旁边的数字改短后只空出一点点时，偶尔仍会误报放不下。
- 手动加的大字伸到上一行，再改长上一行的金额，两边可能碰到。保存前看一下预览。

## 从源码运行

在 Apple 芯片的 Mac 上安装 [Python 3.12](https://www.python.org/downloads/macos/)，在终端运行：

```sh
git clone https://github.com/DogcanAmee/pdf-gaizi.git
cd pdf-gaizi
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-build.txt
python -m pdf_rewrite.app
```

命令行、浏览器模式、测试和打包步骤见[开发说明](docs/开发说明.md)。

## 许可

本项目采用 GNU Affero General Public License v3.0（AGPL-3.0），全文见 [LICENSE](LICENSE)。
PyMuPDF 提供 AGPL-3.0 和商业许可，本项目使用其 AGPL-3.0 许可。

其他直接依赖的许可包括 fontTools、FastAPI 和 PyObjC（Cocoa、WebKit）的 MIT，Pillow 的 MIT-CMU，Uvicorn 的 BSD-3-Clause。
打包工具 PyInstaller 采用 GPL-2.0-or-later，并附有打包分发例外条款。

[![Powered by Alma](https://alma.now/badge.svg)](https://alma.now)
