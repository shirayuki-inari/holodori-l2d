# holodori-l2d

简体中文 | [English](README.en.md)

非官方的 `hololive Dreams` Live2D 模型导出工具：搜索卡牌或角色，选中后自动下载游戏资源，生成可在 Cubism 播放器和 VTube Studio 中使用的模型文件夹（可选打包为 ZIP）。

> 本项目与 COVER、QualiArts、Live2D 均无官方关联。仓库不包含任何游戏素材；生成的文件仍属于原权利人，使用前请阅读[版权声明](COPYRIGHT.md)。

## 安装

需要 Python 3.10+ 和网络连接，无需 Git。以下命令以 `1.0.1` 为例。升级时，运行[最新 Release](https://github.com/shirayuki-inari/holodori-l2d/releases/latest) 的安装命令。

### Windows

安装 [Python 3.13](https://www.python.org/downloads/windows/)，在想保存模型的文件夹中打开 PowerShell，依次运行：

```powershell
py -3.13 -m pip install --upgrade "holodori-l2d[assets] @ https://github.com/shirayuki-inari/holodori-l2d/releases/download/v1.0.1/holodori_l2d-1.0.1-py3-none-any.whl"
py -3.13 -m holodori_l2d
```

安装后也可以下载 Release 附带的 `run_live2d.bat`，放到想保存模型的文件夹中双击运行。

### macOS / Linux

在想保存模型的文件夹中打开终端，依次运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade "holodori-l2d[assets] @ https://github.com/shirayuki-inari/holodori-l2d/releases/download/v1.0.1/holodori_l2d-1.0.1-py3-none-any.whl"
.venv/bin/python -m holodori_l2d
```

开发者也可以从源码安装：`git clone` 本仓库后，在项目目录运行 `python -m pip install -e ".[assets]"`。

## 快速开始

启动后，输入卡牌名、角色名、英文角色名或角色编号（支持部分匹配，留空浏览全部），然后在列表中选择：

| 按键 | 作用 |
| --- | --- |
| ↑ ↓ / PageUp PageDown | 移动 / 翻页 |
| 空格 | 勾选或取消（可多选） |
| A | 全选 / 清空 |
| Enter | 下载勾选项；未勾选时下载当前项 |
| Z | 开关 ZIP 打包（默认关；列表顶部显示当前状态） |
| P | 打包当前角色的全部模型为一个 ZIP（会先确认） |
| Esc | 返回重新搜索 |
| Ctrl+C | 退出 |

列表中“暂无模型”的卡牌不能选择，“已导出”表示输出目录里已有该模型。下载时每个模型只占一行进度，完成后显示保存位置；下载完成后会回到搜索框，可以继续搜索。

开启 ZIP 打包后，只选一个模型时生成 `<文件夹名>.zip`；一次下载多个模型时，所有成功导出的文件夹打包进同一个 `live2d_<日期-时间>.zip`。

导出结果在当前目录的 `output/` 下。把模型文件夹整个复制到 VTube Studio 的 `Live2DModels/` 即可使用。

## 常用命令

```powershell
holodori-l2d "宝物"                                # 直接搜索并进入选择列表
holodori-l2d "We are hololive!" --character 00023  # 同名卡牌按角色筛选
holodori-l2d "寶藏" --lang cht                     # 使用繁体中文数据搜索
holodori-l2d --pack-character "白上吹雪"           # 打包角色全部模型（也可用角色编号）
holodori-l2d 04016-5-uniq-0079-00                  # 按卡牌 ID / 模型 ID / 资源名下载
holodori-l2d --batch batch.txt                     # 批量下载
holodori-l2d-search "宝物"                         # 只查询，输出 JSON
```

`holodori-l2d` 也可以写成 `python -m holodori_l2d`。

### 角色整包

在列表中按 **P**，或使用 `--pack-character`，会导出该角色在资源目录中的**全部**模型（包括没有对应卡牌的服装模型），生成 `output/<角色名>.zip`。ZIP 内每个模型一个文件夹，另有 `holodori-character.json` 记录模型清单。

全部模型导出成功后才会生成 ZIP。更新已有角色整包需加 `--force`。如果同名 ZIP 不是本工具生成的，新 ZIP 名会追加角色编号。

### 按 ID 下载

接受三种写法：卡牌 ID `04016-5-uniq-0079-00`、模型 ID `04016-uniq-0079-00`、资源名 `live2d_mdl_04016-uniq-0079-00`。输出文件夹为 `live2d_<模型ID>`，模型文件沿用游戏内的名称。

按卡牌 ID 导出时，工具优先使用已经缓存的官方卡牌与模型对应关系，包括卡牌奖励的服装。没有对应的卡牌缓存时，可继续使用模型 ID 或资源名直连指定模型。

### 批量下载

UTF-8 文本文件，每行写一个 ID（同上三种写法）和保存文件夹名，用第一个空格或 Tab 分隔；文件夹名可以包含空格，`#` 开头的行为注释：

```text
# ID 保存文件夹名
00006-5-uniq-0007-00 fubuki-狐のお宮でこんこんこん
live2d_mdl_00024-nrml-0020-00 my model 2
```

每行独立处理，出错不影响其他行；每行完成后输出一行结果。同一批次中的文件夹名不能重复。加 `--zip` 时，所有成功导出的文件夹打包进一个以批量文件命名的 ZIP（如 `batch.zip`）。

### 仅查询

`holodori-l2d-search` 输出 JSON，适合脚本使用。`model_exists` 为 `true` 时，可把结果中的 `resource_name` 交给 `holodori-l2d` 下载。

搜索匹配的是游戏原文：简体与繁体（`--lang`）不会互相转换。

## 输出内容

```text
output/
├─ 独占宝物♡水力加农炮/
│  ├─ 独占宝物♡水力加农炮.model3.json   ← 用播放器打开这个文件
│  ├─ 独占宝物♡水力加农炮.moc3
│  ├─ 独占宝物♡水力加农炮.physics3.json
│  ├─ 独占宝物♡水力加农炮.4096/         纹理
│  ├─ 独占宝物♡水力加农炮.vtube.json    VTube Studio 配置
│  ├─ icon.jpg                           卡牌缩略图
│  ├─ expressions/                       表情
│  └─ motions/                           动作（仅启用实验性动作时）
└─ 独占宝物♡水力加农炮.zip               仅开启 ZIP 打包时
```

- **命名**：从搜索列表下载时，文件夹和模型文件以卡牌名命名；卡牌重名时，文件夹名会追加角色名或 ID。Windows 不允许的符号会转为全角。
- **图标**：`icon.jpg` 来自对应卡牌的缩略图。找不到唯一对应的缩略图时跳过，不会借用其他卡牌的图片。
- **VTube Studio 配置**：`.vtube.json` 只在首次导出时生成，之后即使加 `--force` 也不会改写，以保留你在 VTube Studio 中的设置。
- **覆盖规则**：已有文件内容不同时默认报错，加 `--force` 才会覆盖；已有的同名 ZIP 也只在加 `--force` 时更新。
- **ZIP 内容**：打包时跳过符号链接，只收录导出目录内的普通文件。
- **重新导出**：`.holodori-model.json` 记录本工具生成的文件。重新导出时，会删除上次生成、这次不再生成的文件；你自己放入的文件、`.vtube.json` 和 `icon.jpg` 不会被删除。输出根目录下的隐藏目录 `.holodori-locks/` 用于协调多个进程同时导出和打包。

## 选项

| 选项 | 说明 |
| --- | --- |
| `--lang chs\|cht` | 搜索使用简体（默认）或繁体中文数据 |
| `--character <名称或编号>` | 在交互搜索中按角色筛选 |
| `--refresh` | 更新卡牌目录。ID 或批量模式下刷新下载用的资源索引 |
| `-o, --output-root <目录>` | 输出目录，默认 `./output` |
| `--cache-root <目录>` | 下载和查询缓存目录，默认使用系统的 `holodori-l2d` 用户缓存目录 |
| `--zip` | 额外生成 ZIP；多个模型打包进同一个 ZIP（交互列表中也可按 Z 切换） |
| `--json` | 详细结果以 JSON 写入标准输出，进度写入标准错误（按 ID、`--batch`、`--pack-character`） |
| `--force` | 覆盖内容不同的已有输出 |
| `--experimental-motions` | **实验性**：同时导出候选动作 |
| `--motion-level <等级>` | 配合上一项选择动作等级，默认 `lv05` |
| `--app-version <版本>` | 适用于交互搜索和 `--pack-character`。默认 `auto`，已知版本过期后自动查询官方商店并重试 |
| `--catalog <文件>` | 使用指定的资源索引文件 |
| `--version` | 显示版本 |

命令出错或有下载失败时，退出码不为 0。

## 还原范围与局限

- MOC3 与纹理 PNG 原样复制；表情、物理由游戏数据转换为 Cubism JSON。
- **动作是实验性的**：由 Unity 动画曲线近似重建，过渡时间统一为 0.5 秒，与游戏内播放不一定一致；导出的是索引中共用的候选动作，并非针对该角色逐个确认的动作。
- `.vtube.json` 只包含名称、模型和图标引用，追踪参数和热键需要在 VTube Studio 中设置。
- 预览表情可使用 Cubism Viewer (for OW)；请打开 `.model3.json`，不要只打开 `.moc3`。

## 进阶：处理已提取的资源

如果已用 [holodori-asset-tools](https://github.com/HolodoriDB/holodori-asset-tools) 提取了模型包和表情包，可以直接重建：

```powershell
holodori-l2d-rebuild "D:\extracted\live2d_mdl_04016-uniq-0079-00" -o "D:\exports\model"
```

实验性动作转换可用 `--motion-bundle`（可重复）或 `--motion-dir` 加 `--motion-pattern` 指定原始的 `live2d_mot_*` Unity 包。

## 数据来源与隐私

卡牌搜索从游戏官方接口获取主数据。搜索和下载共用从官方接口获取的 Octo 资源索引，指定 `--catalog` 时两者都使用该文件。刷新索引会先从 HolodoriDB 的 GitHub 仓库读取客户端版本和 Octo 配置。资源解密和提取使用 [holodori-asset-tools](https://github.com/HolodoriDB/holodori-asset-tools)。工具不需要游戏账号或登录信息。

下载和查询在不同工作目录之间共用缓存。Windows 默认使用 `%LOCALAPPDATA%\holodori-l2d\Cache`，macOS 使用 `~/Library/Caches/holodori-l2d`，Linux 使用 `$XDG_CACHE_HOME/holodori-l2d`（默认 `~/.cache/holodori-l2d`）。查询数据在缓存的 `master/` 子目录，之后可离线搜索。

已有的项目缓存可通过 `holodori-l2d --cache-root ./input/.holodori_assets` 继续使用。单独运行 `holodori-l2d-search` 时，`--cache-root` 直接指向查询缓存，例如 `./input/.holodori_assets/master`。

## 开发

```powershell
python -m pip install -e ".[test]"
python -m pytest -q
```

测试只使用合成数据。`input/`、`output/` 和模型文件已加入 `.gitignore`，请勿把下载或导出的素材提交到仓库。

## 许可

本项目的代码以 [MIT 许可证](LICENSE)发布。该许可**仅适用于本仓库的代码**，不适用于工具下载或生成的游戏素材；素材的权利说明见 [COPYRIGHT.md](COPYRIGHT.md)。下载与使用前请自行确认符合游戏服务条款。
