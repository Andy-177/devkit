"""配方文件(recipe.json)的加载与校验。

配方是一个 JSON 文件，所有字段都是可选的::

    {
      "clone": {
        "repo": "https://github.com/xxx/yyy.git",   # 有 clone 就必须有 repo
        "branch": "main",                            # 缺省/null/"" -> 默认分支
        "depth": 1,                                  # 0/null -> 完整历史，>0 -> 浅克隆深度
        "commit": null,                              # 可选，克隆后检出该提交
        "submodule": false                           # true -> 等价于 git clone --recursive
      },
      "download": [
        "https://example.com/tool.zip",                    # 总是下载
        {"url": "https://example.com/win.exe", "system": "win_amd64"},   # 仅当系统匹配才下载
        {"url": "https://example.com/mac.dmg", "system": ["macos_arm64", "macos_amd64"]}
      ],
      "unzip": [
        "toolchain.zip",                                   # 简写: 总是解压，套同名子目录
        {"file": "toolchain.zip", "system": "win_amd64"},  # 仅系统匹配才解压
        {"file": "assets.zip", "extract": true}            # 直接铺到目标目录，不套子目录
      ],
      "unpack": [
        "https://example.com/tool.zip",                    # 下载并解压（简写）
        {"url": "https://example.com/win.zip",
         "system": "win_amd64", "extract": true}           # 仅系统匹配才下载解压
      ],
      "env": [
        {"key": "hello", "value": "world"},                # 全局环境变量
        {"key": "world", "value": "hello;world",
         "system": "win_arm64"}                            # 仅系统匹配的项才生效
      ],
      "data": ["build.sh", 0],
      "jobs": {
        "build-windows": {
          "system": "win_amd64",          # 与当前系统不一致则跳过该工作流
          "skip": true,                   # 顺序走到这个作业时跳过它（被 next/linkup 指到时仍执行）
          "linkup": "prepare",            # 联动: 和 prepare 一起并发执行（字符串或列表）
          "env": [{"key": "CC", "value": "clang"}],   # 覆盖合并到全局 env 上
          "steps": {
            "init-msys2": {
              "run": [
                ["msys2-base.exe"],         # 一条命令（能解析成程序就直接启动）
                ["buildsh.bat", "-c", 0],   # 数字表示引用 data 中对应下标的数据
                ["echo hello"]              # 一条命令（解析不出程序就交给 shell）
              ],
              "env": [{"key": "CC", "value": "gcc"}],  # 再覆盖合并到 job 的 env 上
              "call": {
                "hello.json": {"var": "hello"}   # 相对本配方文件的路径 + 参数对象
              }
            }
          }
        }
      }
    }

download/unzip/unpack 语法一致，都是"字符串简写"或"对象项"（``system`` 过滤）：

* download 的键是 ``url``，纯下载，只有 ``url`` 和 ``system`` 两个字段；
* unzip 的键是本地文件 ``file``，可再带 ``extract``；本地 zip 文件按
  "配方目录 -> 克隆的 workspace -> 配方工作目录"顺序查找；
* unpack 的键是 ``url``，可再带 ``extract``；先从 ``url`` 下载 zip 到
  ``<配方工作目录>/.dkcache``，再解压释放；
* unzip/unpack 都解压到配方自己的工作目录（``<workdir>/<配方名>``，默认 ``.devkit``
  下）；``extract:true`` 时把压缩包里的内容直接铺到该目录，否则先建一个与压缩包
  同名的子目录再解压进去。

``run`` 永远是"双层列表"：第一层是要执行的命令列表，第二层才是一条命令。第一层
里命令的位置就是执行顺序，第 0 条跑完跑第 1 条，依次往下::

    "run": [["echo a"], ["echo b"]]   # 两条命令: 先 echo a，再 echo b

即使只有一条命令，也要保留第一层列表::

    "run": [["echo a"]]               # 一条命令

第二层列表是一条命令，里面的元素可以是字符串、数字（data 下标），或引用对象
``{"data": 下标}`` / ``{"params": 名字}`` / ``{"global": 名字}``。运行时先做替换，
然后按下面的规则解析成一条命令：

* 第一个片段是绝对路径，或者能在工作区里找到同名文件 -> 当作"可执行文件 + 参数"
  直接启动（不走 shell）；
* 否则把各片段按空格拼成一条 shell 命令行，交给系统 shell。

因此 ``[["echo a"]]``、``[["echo", 0, ">", "out.txt"]]`` 走 shell；而
``[["C:/Python/python.exe", "-c", 0]]``、``[["tool.exe", "-v"]]`` 直接启动。

``exec`` 和 ``eval`` 是步骤字段，与 ``run`` 平级。一个步骤里的执行顺序是
``run`` -> ``call`` -> ``exec`` -> ``eval``。``exec`` 是"脚本列表"：每个脚本是"行列表"，
每一行是一个 Python 源码字符串；行与行之间用换行拼接，然后整体交给 Python ``exec``。
``eval`` 是表达式列表，按顺序用 Python ``eval`` 求值。每个脚本、每个表达式都是**独立的**
``exec``/``eval`` 调用，命名空间互不共享；可使用表达式系统提供的 ``get_recipe_path()`` /
``get_system_info()`` 等函数。失败按该步骤的 ``errskip``/``trigger``/``forward`` 处理::

    "init": {
      "run": [["echo", "hi"]],
      "exec": [
        ["x = 1", "print(x)"],       # 第一个脚本: 两行，同一个 exec 内共享命名空间
        ["y = 2", "print(y)"]        # 第二个脚本: 独立命名空间，读不到 x
      ],
      "eval": ["1 + 1", "print('ok')"]  # 每个表达式也各自独立
    }

执行顺序是固定的，没有集中式编排：``clone`` 克隆 -> ``fetch``（按列表顺序，下载到配方目录）
-> ``download``（按列表顺序，下载到配方工作目录）-> ``unzip``（按列表顺序）-> ``unpack``（按列表顺序，解压到配方工作目录）
-> ``pull``（按列表顺序，缓存/解压到配方目录）-> ``jobs``（按声明顺序）。编排的权利下放到步骤里，
步骤的控制字段（全部可选）::

    "init": {
      "run": [...],
      "call": {"child.json": {"var": "hello"}},  # 调用子配方，参数用 {"global": "var"} 引用
      "exec": [...],        # Python 脚本列表（在 run/call 之后执行）
      "eval": [...],        # Python 表达式列表（在 exec 之后执行）
      "skip": true,         # 顺序走到这个步骤时跳过它（被 jump/linkup/forward/trigger/switch/invoke 指到时仍然执行）
      "errskip": "stop",    # 失败等级: crash/stop/proceed/skip（缺省 stop）
      "linkup": ["other"],  # 联动: 和 other 等步骤一起并发执行
      "jump": "step-x",     # 执行完这个步骤后跳转到 step-x
      "next": null,         # 切换作业: null=结束本作业继续下一个作业，"作业名"=跳到该作业
      "forward": {
        "jump": {"src": "dst"},      # 跳转表: src 执行完后跳转到 dst
        "redirect": {"src": "dst"},  # 重定向表: 走到 src 时不执行它，直接跳到 dst
        "back": ["src"],             # 写在目标步骤 X 上: src 执行完后跳回 X
        "reback": ["src"]            # 写在目标步骤 X 上: 走到 src 时不执行，直接跳回 X
      },
      "trigger": {
        "success": {"jump": "on-ok"},    # 成功后跳到 on-ok
        "error": {"invoke": "recover"}   # 失败（proceed/skip）后调用 recover
      },
      "switch": {
        "selector": "1 + 1",             # Python 表达式，或 {"data":0}/{"params":"x"}/{"global":"x"}
        "case": {
          "2": {"jump": "two"},          # selector 结果转成字符串后匹配 case 的键
          "3": {"invoke": "three"}
        }
      },
      "invoke": "step-e"     # 本步骤成功后调用 step-e，step-e 执行完回到本步骤的下一步
    }

* ``run`` 的每个元素可以是字符串、数字（``data`` 下标），或引用对象
  ``{"data": 下标}`` / ``{"params": 名字}`` / ``{"global": 名字}``；
  ``params`` 来自 ``invoke`` 传参，``global`` 来自 ``call`` 传参，两者互不相通；
* ``call`` 的格式是 ``{"相对路径": {"参数名": 值}}``；子配方用 ``{"global": "参数名"}``
  引用，``data`` 只作为子配方的常量数据，不再接收 ``call`` 参数；``call`` 参数会
  继承给更深层的 ``call``（同名覆盖）；
* ``skip``/``linkup`` 只影响"顺序流过"：被 ``jump``/``forward``/``trigger``/``switch``/
  ``invoke``/``linkup`` 明确指到的步骤照常执行。``linkup`` 指到的步骤如果没有
  ``skip:true``，联动跑完后顺序走到它时会再执行一次；
* 失败等级 ``errskip``（缺省 ``stop``，只能是 crash/stop/proceed/skip 之一）：
  - ``crash``: 打印报错，整个构建立即中止（不理会作业级的 errskip）；
  - ``stop``: 打印报错，终止当前作业，由所在作业的 ``errskip`` 决定最终收场；
  - ``proceed``: 只终止出错的步骤（联动的步骤继续跑完），再按去向跳转，作业继续；
  - ``skip``: 终止出错的步骤和它联动的步骤，再按去向跳转，作业继续；
  - ``proceed``/``skip`` 的去向：``trigger.error`` > ``jump`` > 属于该步骤的
    ``forward.jump``/``back`` 边 > 顺序下一步；
  - ``crash``/``stop`` 不会执行 ``trigger.error``，直接中止或终止作业；
  - 被 errskip 处理掉的失败会让整个构建最终以非 0 退出码结束；
* 成功后的去向优先级：``next`` > ``switch`` 命中的 case > ``trigger.success`` >
  ``invoke`` > ``jump`` > 属于该步骤的 ``forward.jump``/``back`` 边 > 顺序下一步；
* ``trigger.success``/``trigger.error`` 和 ``switch`` 的 case 都是"动作对象"，每个动作
  只能有 ``jump`` 或 ``invoke`` 之一；``jump`` 的目标是当前作业里的步骤名；
* ``invoke`` 是步骤级调用：当前步骤成功后执行目标步骤，目标步骤执行完再回到当前
  步骤的下一步；``invoke`` 可以嵌套，``params`` 只对目标步骤可见。``switch``/
  ``trigger`` 里的 ``invoke`` 语义相同；
* ``switch.selector`` 是字符串时按 Python 表达式求值（完整 builtins，另含表达式系统的
  辅助函数和 ``data``/``params``/``globals`` 三个变量）；求值结果转成字符串后与
  ``case`` 的键比较。未知的裸名字按字面字符串处理，因此 ``"selector": "hello"``
  可以匹配 ``"case": {"hello": ...}``。selector 也可以直接写引用对象；selector
  求值失败会强制终止整个工作流，不受 ``errskip`` 影响；
* ``forward.back``/``forward.reback`` 写在"要跳回的目标步骤"上，列表里是触发回跳的
  步骤：``back`` 在列出的步骤执行完后跳回声明它的步骤，``reback`` 在走到列出的步骤
  时不执行、直接跳回声明它的步骤；
* ``forward.jump``/``forward.redirect``/``back``/``reback`` 在同一个作业内汇总生效；
  同一个源步骤不能同时出现在"执行后跳转"和"不执行直接跳转"两类规则里，引用了不存在
  的步骤/作业都会报错；
* ``linkup`` 组里任何一个步骤失败，按发起联动的那个步骤的 ``errskip`` 处理：``proceed``
  时联动的步骤继续跑完，``skip``/``stop``/``crash`` 时整个组一起被终止。

作业（jobs 里的每个工作流）也有 ``skip``/``linkup``/``errskip`` 三个控制字段（全部可选）::

    "build": {
      "system": "win_amd64",
      "skip": true,           # 顺序走到这个作业时跳过它（被 next/linkup 指到时仍执行）
      "linkup": "prepare",    # 联动: 和 prepare 一起并发执行（值是作业名或作业名列表）
      "errskip": "proceed",   # 失败等级: crash/proceed/skip（缺省 proceed）
      "steps": {...}
    }

* ``skip:true`` 的作业顺序走到时跳过，被 ``next``/``linkup`` 指到时照常执行；
* 失败等级 ``errskip``（缺省 ``proceed``，只能是 crash/proceed/skip 之一）：
  - ``crash``: 打印报错，整个构建立即中止；
  - ``proceed``: 终止出错的作业，它联动的作业继续跑完，然后执行下一个作业；
  - ``skip``: 强行终止出错的作业和它联动的作业，然后执行下一个作业；
* ``linkup`` 的作业和发起联动的作业并发执行（每个作业内部的步骤仍按自己的顺序跑），
  联动组里任何一个作业失败，按发起联动的那个作业的 ``errskip`` 处理（``proceed`` 时
  联动的作业跑完，否则整组终止）；被联动的作业如果没有 ``skip:true``，联动跑完后顺序
  走到它时会再执行一次；
* 联动期间子进程的 stdin 守卫照常生效（整个联动组共用，任何成员读 stdin 就整组杀掉）；
* 被作业级 errskip 处理掉的失败会让整个构建最终以非 0 退出码结束。

联动是并发执行，期间子进程的 stdin 不是终端，而是一个装满空行的临时文件：只要哪个
并发子进程去读 stdin，就说明这个程序需要人输入，devkit 会立刻杀掉整个联动组并报错。
交互式程序请不要联动（不联动就会继承真正的终端，交互正常）。

环境变量用 ``env`` 块声明（可选），可以放在三处：顶层（与 ``download`` 平级）、
作业内（与 ``system`` 平级）、步骤内（与 ``run`` 平级）。格式是一个列表::

    "env": [
        {"key": "hello", "value": "world"},
        {"key": "world", "value": "hello;world", "system": "win_arm64"}
    ]

每项 ``key`` 必填且非空，``value`` 必填（字符串，可为空串），``system`` 可选（字符串
或字符串列表，缺省对所有系统生效，只有当前系统匹配的项才参与合并）。

``area`` 是 ``env`` 的变种，格式相同，三处都能写（顶层与 ``download`` 平级）。
两者每一级的逻辑完全一样，只是层数不同：

* 从上层继承的环境起底（顶层配方为空；被 ``call`` 调用的子配方默认继承调用方步骤
  的环境）；
* 依次叠加配方级、作业级、步骤级；每一级都一样：若该级写了 ``area``，就强制覆盖
  继承下来的结果以及同级的 ``env``，只保留自身 area（空 area 也是一条覆盖线，会把
  环境清空）；否则把同级 ``env`` 覆盖合并到当前结果上（同 key 覆盖、异 key 合并）；
* 因此上层若用了 ``area``，从它继承下来的 area 仍可被下层的 ``env`` 修改；
* 同一个块内重复的 key，后出现的覆盖先出现的；
* 合并结果只增量叠加在进程自身环境之上，最后交给每个 ``run`` 的子进程。

顶层 ``area`` 的用处是让子配方**不接受**从调用方继承来的环境：子配方一旦在顶层写了
``area``，就只用自己的 area。

``data`` 只保存常量数据，不再接收 ``call`` 参数。``run`` 里可以用数字下标或
``{"data": 下标}`` 引用它；被 ``call`` 调用的子配方用自己的 ``data``，``call`` 参数
通过 ``{"global": "参数名"}`` 访问::

    "data": ["build.sh", "debug"],
    "run": [["buildsh.bat", {"data": 1}]]

``expression`` 字段可写在顶层、作业、步骤三处（默认关闭），打开后任意字符串里
的 ``?!{{python_expression}}`` 会在运行时求值（完整 builtins，另含
``get_recipe_path()`` / ``get_system_info()`` 等）。``true`` 开启全部，字符串列表是
功能/字段白名单（``clone``、``fetch``、``download``、``unzip``、``unpack``、
``pull``、``env``、``area``、``data``、``system``、``run``、``call``），``false`` 关闭并
覆盖上层。求值失败会强制终止整个工作流，不受 ``errskip`` 影响。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from devkit.errors import RecipeError
from devkit.expr import get_effective_expression, should_eval_expression

#: 目录形式的配方路径会依次尝试这些文件名
RECIPE_NAMES = ("recipe.json",)

#: ``step.next`` 为 null（结束本作业、继续下一个作业）时用它表示
NEXT_JOB = ""

#: 步骤的 errskip 等级
STEP_ERR_CRASH = "crash"
STEP_ERR_STOP = "stop"
STEP_ERR_PROCEED = "proceed"
STEP_ERR_SKIP = "skip"
STEP_ERR_LEVELS = (STEP_ERR_CRASH, STEP_ERR_STOP, STEP_ERR_PROCEED, STEP_ERR_SKIP)
#: 作业的 errskip 等级（比步骤少一档：没有 stop，缺省是 proceed）
JOB_ERR_CRASH = "crash"
JOB_ERR_PROCEED = "proceed"
JOB_ERR_SKIP = "skip"
JOB_ERR_LEVELS = (JOB_ERR_CRASH, JOB_ERR_PROCEED, JOB_ERR_SKIP)

#: 步骤 errskip 缺省: 只终止当前作业，由作业的 errskip 收场
DEFAULT_STEP_ERRSKIP = STEP_ERR_STOP
#: 作业 errskip 缺省: 终止出错的作业，联动的作业跑完再继续下一个作业
DEFAULT_JOB_ERRSKIP = JOB_ERR_PROCEED

_KNOWN_TOP_KEYS = {"clone", "fetch", "download", "unzip", "unpack", "pull", "env", "area", "data", "jobs", "expression"}
_KNOWN_CLONE_KEYS = {"repo", "branch", "depth", "commit", "submodule"}
_KNOWN_JOB_KEYS = {"system", "env", "area", "steps", "skip", "linkup", "errskip", "expression"}
_KNOWN_STEP_KEYS = {
    "run",
    "call",
    "exec",
    "eval",
    "env",
    "area",
    "skip",
    "errskip",
    "linkup",
    "jump",
    "next",
    "forward",
    "switch",
    "trigger",
    "invoke",
    "system",
    "expression",
}
_KNOWN_FORWARD_KEYS = {"jump", "redirect", "back", "reback"}
_KNOWN_TRIGGER_KEYS = {"success", "error"}
_KNOWN_ACTION_KEYS = {"jump", "invoke"}
_KNOWN_SWITCH_KEYS = {"selector", "case"}
_KNOWN_INVOKE_KEYS = {"step", "params"}
_KNOWN_ENV_KEYS = {"key", "value", "system"}

#: ``run`` 里的引用对象: ``{"data": n}`` / ``{"params": name}`` / ``{"global": name}``
_REF_KEYS = {"data", "params", "global"}


@dataclass(frozen=True)
class Clone:
    """克隆配置: 一个 git 仓库。"""

    repo: str
    branch: str | None = None
    depth: int | None = None
    commit: str | None = None
    submodule: bool = False


@dataclass(frozen=True)
class DownloadSpec:
    """一个下载项，可带系统过滤。``systems`` 为 None 表示所有系统都下载。"""

    url: str
    systems: tuple[str, ...] | None = None

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class FetchSpec:
    """与 :class:`DownloadSpec` 行为一致，但下载到配方所在目录。"""

    url: str
    systems: tuple[str, ...] | None = None

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class UnzipSpec:
    """一个解压项: 一个本地 zip 文件，可带系统过滤与 extract 选项。

    ``systems`` 为 None 表示总是解压。``extract`` 为 True 时把压缩包里的内容直接
    铺到目标目录，否则先建一个与压缩包同名的子目录再解压进去。
    """

    file: str
    systems: tuple[str, ...] | None = None
    extract: bool = False

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class UnpackSpec:
    """一个下载并解压项: 一个 zip URL，可带系统过滤与 extract 选项。

    下载的压缩包缓存到下载目录的 ``.dkcache`` 子目录，解压释放到下载目录。
    ``extract`` 语义同 :class:`UnzipSpec`。
    """

    url: str
    systems: tuple[str, ...] | None = None
    extract: bool = False

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class PullSpec:
    """与 :class:`UnpackSpec` 行为一致，但缓存与解压都在配方所在目录。

    与 ``unpack`` 不同，``pull`` 的 ``extract`` 默认值为 ``True``。
    """

    url: str
    systems: tuple[str, ...] | None = None
    extract: bool = True

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class EnvEntry:
    """一条环境变量: ``key=value``，可带系统过滤。

    ``systems`` 为 None 表示对所有系统生效。仅当当前系统匹配时才参与环境合并。
    """

    key: str
    value: str
    systems: tuple[str, ...] | None = None

    def matches(self, system: str) -> bool:
        return self.systems is None or system in self.systems


@dataclass(frozen=True)
class StepInvoke:
    """步骤级调用: ``invoke: "step"`` 或 ``invoke: {"step": ..., "params": {...}}``。"""

    step: str
    params: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class StepAction:
    """一个去向动作: ``jump`` 和 ``invoke`` 二选一。"""

    jump: str | None = None
    invoke: StepInvoke | None = None


@dataclass(frozen=True)
class StepTrigger:
    """步骤的 ``trigger``: 成功/失败后的动作。"""

    success: StepAction | None = None
    error: StepAction | None = None


@dataclass(frozen=True)
class StepSwitch:
    """步骤的 ``switch``: 成功后按 selector 的值选择 case 动作。"""

    selector: Any = None
    cases: tuple[tuple[str, StepAction], ...] = ()


@dataclass(frozen=True)
class StepForward:
    """步骤的 ``forward``: 纯转发规则表。"""

    jump: tuple[tuple[str, str], ...] = ()
    redirect: tuple[tuple[str, str], ...] = ()
    back: tuple[str, ...] = ()
    reback: tuple[str, ...] = ()


@dataclass(frozen=True)
class Step:
    """一个步骤: 依次执行 run 中的指令，然后调用 call 中的配方，最后执行 exec/eval。

    ``run`` 永远是双层列表：第一层是要执行的命令列表（按位置决定顺序），第二层是
    一条命令，只能由字符串/数字/引用对象组成（数字是 data 下标）。运行时若第一个
    片段是绝对路径或工作区里的已有文件，就"可执行文件 + 参数"直接启动，否则各片段
    按空格拼成一条 shell 命令行。

    ``exec`` 是 Python 脚本列表（脚本 -> 行 -> 源码字符串），``eval`` 是 Python 表达式列表；
    两者在 ``run``/``call`` 之后执行。每个脚本/表达式都是独立的调用，命名空间互不共享，
    失败按 ``errskip`` 处理。
    """

    name: str
    run: tuple[tuple[Any, ...], ...] = ()
    call: tuple[tuple[str, tuple[tuple[str, Any], ...]], ...] = ()
    execs: tuple[tuple[str, ...], ...] = ()
    evals: tuple[str, ...] = ()
    env: tuple[EnvEntry, ...] = ()
    area: tuple[EnvEntry, ...] | None = None
    skip: bool = False
    errskip: str = DEFAULT_STEP_ERRSKIP
    linkup: tuple[str, ...] = ()
    jump: str | None = None
    next: str | None = None
    forward: StepForward = StepForward()
    switch: StepSwitch | None = None
    trigger: StepTrigger = StepTrigger()
    invoke: StepInvoke | None = None
    system: str | None = None
    expression: bool | tuple[str, ...] | None = None


@dataclass(frozen=True)
class Job:
    """一个工作流，仅在当前系统与 ``system`` 一致时执行。"""

    name: str
    system: str | None = None
    env: tuple[EnvEntry, ...] = ()
    area: tuple[EnvEntry, ...] | None = None
    steps: tuple[Step, ...] = ()
    skip: bool = False
    linkup: tuple[str, ...] = ()
    errskip: str = DEFAULT_JOB_ERRSKIP
    expression: bool | tuple[str, ...] | None = None

    def matches(self, system: str) -> bool:
        return self.system is None or self.system == system


@dataclass(frozen=True)
class Recipe:
    """解析后的配方。"""

    path: Path
    clone: Clone | None = None
    fetches: tuple[FetchSpec, ...] = ()
    downloads: tuple[DownloadSpec, ...] = ()
    unzips: tuple[UnzipSpec, ...] = ()
    unpacks: tuple[UnpackSpec, ...] = ()
    pulls: tuple[PullSpec, ...] = ()
    env: tuple[EnvEntry, ...] = ()
    area: tuple[EnvEntry, ...] | None = None
    data: tuple[Any, ...] = ()
    jobs: tuple[Job, ...] = field(default_factory=tuple)
    expression: bool | tuple[str, ...] | None = None

    @property
    def dir(self) -> Path:
        return self.path.parent


def resolve_recipe_path(path: str | Path) -> Path:
    """把用户给出的路径解析成具体的配方文件路径。

    目录的话找 ``recipe.json``。
    """
    p = Path(path).expanduser()
    if p.is_dir():
        for name in RECIPE_NAMES:
            cand = p / name
            if cand.is_file():
                return cand
        raise RecipeError(f"目录 {p} 中没有找到 {'/'.join(RECIPE_NAMES)}")
    if not p.is_file():
        raise RecipeError(f"配方文件不存在: {p}")
    return p


def load_recipe(path: str | Path) -> Recipe:
    """读取并校验一个配方文件。"""
    file_path = resolve_recipe_path(path)
    try:
        text = file_path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RecipeError(f"无法读取配方 {file_path}: {exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RecipeError(f"配方 {file_path} 不是合法 JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise RecipeError(f"配方 {file_path} 顶层必须是 JSON 对象")
    return _parse_recipe(file_path, raw)


def _warn_unknown(raw: dict, known: set[str], where: str) -> None:
    for key in raw:
        if key not in known:
            logger.warning("忽略未知字段: {} (in {})", key, where)


def _optional_str(value: Any, where: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RecipeError(f"{where} 必须是字符串")
    return value or None


def _parse_clone(raw: Any, where: str) -> Clone | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    _warn_unknown(raw, _KNOWN_CLONE_KEYS, where)
    repo = raw.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise RecipeError(f"{where}.repo 必填且不能为空")
    branch = _optional_str(raw.get("branch"), f"{where}.branch")
    commit = _optional_str(raw.get("commit"), f"{where}.commit")
    submodule = _parse_bool(raw.get("submodule"), f"{where}.submodule")
    depth = raw.get("depth")
    if depth is not None:
        if not isinstance(depth, int) or isinstance(depth, bool):
            raise RecipeError(f"{where}.depth 必须是整数")
        if depth < 0:
            raise RecipeError(f"{where}.depth 不能为负数")
        depth = depth or None
    return Clone(
        repo=repo.strip(),
        branch=branch,
        depth=depth,
        commit=commit,
        submodule=submodule,
    )


def _parse_expression(raw: Any, where: str) -> bool | tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, list):
        if not all(isinstance(v, str) for v in raw):
            raise RecipeError(f"{where} 必须是字符串列表")
        return tuple(raw)
    raise RecipeError(f"{where} 必须是 true/false 或字符串列表")


def is_expression_enabled(
    expression: bool | tuple[str, ...] | None,
    feature: str,
    recipe_expr: bool | tuple[str, ...] | None = None,
    job_expr: bool | tuple[str, ...] | None = None,
) -> bool:
    """判断某个功能/字段是否启用表达式。

    当前作用域的 ``expression`` 为 ``None`` 时向上继承 ``job_expr`` / ``recipe_expr``。
    ``None`` 表示继承上级，``True`` 表示全部开启，列表表示白名单，``False`` 表示关闭。
    """
    effective = expression
    if effective is None:
        effective = job_expr
    if effective is None:
        effective = recipe_expr
    return should_eval_expression(effective, feature)


def _parse_system_filter(value: Any, where: str) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return (value,) if value else None
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value) or None
    raise RecipeError(f"{where} 必须是字符串或字符串列表")


def _parse_env_block(raw: Any, where: str) -> tuple[EnvEntry, ...] | None:
    """解析 env/area 环境块。

    格式是一个列表，每项是 ``{"key": ..., "value": ..., "system": ...}``::

        "env": [
            {"key": "hello", "value": "world"},
            {"key": "world", "value": "hello;world", "system": "win_arm64"}
        ]

    ``key`` 必填且非空，``value`` 必填（字符串，可为空串），``system`` 可选
    （字符串或字符串列表，缺省对所有系统生效）。返回 None 表示字段不存在
    （仅用于 ``area`` 区分"没写"和"写成空列表"）。
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise RecipeError(f"{where} 必须是列表")
    entries: list[EnvEntry] = []
    for index, item in enumerate(raw):
        item_where = f"{where}[{index}]"
        if not isinstance(item, dict):
            raise RecipeError(f"{item_where} 必须是对象 (如 {{\"key\": ..., \"value\": ...}})")
        for key in item:
            if key not in _KNOWN_ENV_KEYS:
                raise RecipeError(
                    f"{item_where} 不认识的字段 {key!r}（只能是 key/value/system）"
                )
        key = item.get("key")
        if not isinstance(key, str) or not key:
            raise RecipeError(f"{item_where}.key 必填且必须是非空字符串")
        value = item.get("value")
        if not isinstance(value, str):
            raise RecipeError(f"{item_where}.value 必填且必须是字符串")
        systems = _parse_system_filter(item.get("system"), f"{item_where}.system")
        entries.append(EnvEntry(key=key, value=value, systems=systems))
    return tuple(entries)


def _parse_spec_list(
    raw: Any,
    where: str,
    make,
    url_key: str,
    what: str,
    *,
    allow_extract: bool = True,
    default_extract: bool = False,
) -> tuple:
    """解析 download/fetch/unpack/pull/unzip 这类"列表 + 对象项"的字段。

    每一项要么是字符串（简写，等价于只填了 url/file 的对象），要么是对象::

        {"url": "https://...", "system": "win_amd64"}                    # download/fetch
        {"url": "https://...", "system": "win_amd64", "extract": true}   # unpack/pull
        {"file": "tool.zip",   "system": "win_amd64", "extract": true}   # unzip

    ``system`` 缺省表示所有系统都执行，可给字符串或字符串列表；
    ``extract`` 仅在 ``allow_extract`` 为真时可用，缺省由 ``default_extract`` 决定。
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecipeError(f"{where} 必须是列表")
    allowed = (url_key, "system", "extract") if allow_extract else (url_key, "system")
    specs: list[Any] = []
    for index, item in enumerate(raw):
        item_where = f"{where}[{index}]"
        if isinstance(item, str):
            if not item:
                raise RecipeError(f"{item_where} {what}不能为空")
            if allow_extract:
                specs.append(make(item, None, default_extract))
            else:
                specs.append(make(item, None))
            continue
        if not isinstance(item, dict):
            hint = f'{{"{url_key}": ..., "system": ...}}'
            if allow_extract:
                hint = f'{{"{url_key}": ..., "system": ..., "extract": true}}'
            raise RecipeError(f"{item_where} 必须是{what}字符串或对象 (如 {hint})")
        for key in item:
            if key not in allowed:
                raise RecipeError(
                    f"{item_where} 不认识的字段 {key!r}（只能是 {'/'.join(allowed)}）"
                )
        value = item.get(url_key)
        if not isinstance(value, str) or not value:
            raise RecipeError(f"{item_where}.{url_key} 必填且必须是字符串")
        systems = _parse_system_filter(item.get("system"), f"{item_where}.system")
        if allow_extract:
            raw_extract = item.get("extract")
            extract = default_extract if raw_extract is None else _parse_bool(raw_extract, f"{item_where}.extract")
            specs.append(make(value, systems, extract))
        else:
            specs.append(make(value, systems))
    return tuple(specs)


def _parse_download(raw: Any, where: str) -> tuple[DownloadSpec, ...]:
    """download 用与 unpack/unzip 一致的对象式: 字符串简写或 ``{url, system}``。

    download 是纯下载，没有 ``extract``。
    """
    return _parse_spec_list(raw, where, DownloadSpec, "url", "下载链接", allow_extract=False)


def _parse_fetch(raw: Any, where: str) -> tuple[FetchSpec, ...]:
    """fetch 与 download 语法一致，但下载到配方所在目录。"""
    return _parse_spec_list(raw, where, FetchSpec, "url", "下载链接", allow_extract=False)


def _parse_unzip(raw: Any, where: str) -> tuple[UnzipSpec, ...]:
    return _parse_spec_list(raw, where, UnzipSpec, "file", "zip 文件")


def _parse_unpack(raw: Any, where: str) -> tuple[UnpackSpec, ...]:
    return _parse_spec_list(raw, where, UnpackSpec, "url", "zip 链接")


def _parse_pull(raw: Any, where: str) -> tuple[PullSpec, ...]:
    """pull 与 unpack 语法一致，但缓存/解压到配方目录，且 extract 默认 true。"""
    return _parse_spec_list(
        raw, where, PullSpec, "url", "zip 链接", allow_extract=True, default_extract=True
    )


def _run_scalar(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    return isinstance(value, (str, int, float))


def is_value_ref(value: Any) -> bool:
    """是不是一个 ``{"data"/"params"/"global": ...}`` 引用对象。"""
    return isinstance(value, dict) and len(value) == 1 and next(iter(value)) in _REF_KEYS


def _parse_ref(raw: dict, where: str) -> dict[str, Any]:
    """校验一个引用对象，返回原样（单键字典）。"""
    key, value = next(iter(raw.items()))
    if key == "data":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise RecipeError(f"{where}: data 引用必须是非负整数下标")
    elif not isinstance(value, str) or not value:
        raise RecipeError(f"{where}: {key} 引用必须是非空参数名")
    return raw


def _parse_run(raw: Any, where: str) -> tuple[tuple[Any, ...], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecipeError(f"{where} 必须是列表")
    commands: list[tuple[Any, ...]] = []
    for index, item in enumerate(raw):
        item_where = f"{where}[{index}]"
        if not isinstance(item, list):
            raise RecipeError(f"{item_where} 必须是一个命令列表（run 永远是双层列表）")
        if not item:
            raise RecipeError(f"{item_where} 指令不能为空")
        for part_index, part in enumerate(item):
            part_where = f"{item_where}[{part_index}]"
            if is_value_ref(part):
                _parse_ref(part, part_where)
                continue
            if not _run_scalar(part):
                raise RecipeError(
                    f"{part_where} 的元素必须是字符串、数字或 data/params/global 引用对象"
                )
            if isinstance(part, str) and not part:
                raise RecipeError(f"{part_where} 指令片段不能为空")
        commands.append(tuple(item))
    return tuple(commands)


def _parse_exec(raw: Any, where: str) -> tuple[tuple[str, ...], ...]:
    """exec 是脚本列表: 每个脚本是行列表，每行是一个 Python 源码字符串。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecipeError(f"{where} 必须是脚本列表")
    scripts: list[tuple[str, ...]] = []
    for script_index, script in enumerate(raw):
        script_where = f"{where}[{script_index}]"
        if not isinstance(script, list):
            raise RecipeError(f"{script_where} 必须是行列表")
        lines: list[str] = []
        for line_index, line in enumerate(script):
            if not isinstance(line, str) or not line.strip():
                raise RecipeError(
                    f"{script_where}[{line_index}] 必须是非空字符串（一行 Python 源码）"
                )
            lines.append(line)
        scripts.append(tuple(lines))
    return tuple(scripts)


def _parse_eval(raw: Any, where: str) -> tuple[str, ...]:
    """eval 是 Python 表达式列表。"""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RecipeError(f"{where} 必须是表达式列表")
    expressions: list[str] = []
    for index, expr in enumerate(raw):
        if not isinstance(expr, str) or not expr.strip():
            raise RecipeError(f"{where}[{index}] 必须是非空字符串表达式")
        expressions.append(expr)
    return tuple(expressions)


def _parse_call(raw: Any, where: str) -> tuple[tuple[str, tuple[tuple[str, Any], ...]], ...]:
    """call 是 ``{相对路径: {参数名: 值}}``；参数用 ``{"global": 参数名}`` 引用。"""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是 {{相对路径: {{参数名: 值}}}} 对象")
    calls: list[tuple[str, tuple[tuple[str, Any], ...]]] = []
    for rel, params in raw.items():
        if not isinstance(rel, str) or not rel:
            raise RecipeError(f"{where} 的键必须是配方相对路径")
        if params is None:
            calls.append((rel, ()))
        elif isinstance(params, dict):
            for key in params:
                if not isinstance(key, str) or not key:
                    raise RecipeError(f"{where}.{rel} 的参数名必须是非空字符串")
            calls.append((rel, tuple(params.items())))
        else:
            raise RecipeError(
                f"{where}.{rel} 必须是从参数名到值的对象，例如 {{\"var\": \"hello\"}}"
                "（旧的下标列表写法已不再支持）"
            )
    return tuple(calls)


def _parse_bool(raw: Any, where: str) -> bool:
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise RecipeError(f"{where} 必须是 true/false")
    return raw


def _parse_level(raw: Any, where: str, levels: tuple[str, ...], default: str) -> str:
    if raw is None:
        return default
    if isinstance(raw, str) and raw in levels:
        return raw
    raise RecipeError(f"{where} 必须是 {'/'.join(levels)} 之一")


def _parse_step_name(raw: Any, where: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise RecipeError(f"{where} 必须是非空字符串(步骤名)")
    return raw


def _parse_step_names(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(v, str) and v for v in raw):
        raise RecipeError(f"{where} 必须是步骤名列表")
    return tuple(raw)


def _parse_job_linkup(raw: Any, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str) and raw:
        return (raw,)
    if isinstance(raw, list) and raw and all(isinstance(v, str) and v for v in raw):
        return tuple(raw)
    raise RecipeError(f"{where} 必须是作业名或作业名列表")


def _parse_next(raw: Any, where: str, present: bool) -> str | None:
    if not present:
        return None
    if raw is None:
        return NEXT_JOB
    if not isinstance(raw, str) or not raw:
        raise RecipeError(f"{where} 必须是 null（下一个作业）或非空作业名")
    return raw


def _parse_name_map(raw: Any, where: str) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是 {{原步骤: 目标步骤}} 对象")
    pairs: list[tuple[str, str]] = []
    for src, dst in raw.items():
        if not isinstance(src, str) or not src or not isinstance(dst, str) or not dst:
            raise RecipeError(f"{where} 的键和值都必须是非空字符串(步骤名)")
        pairs.append((src, dst))
    return tuple(pairs)


def _parse_forward(raw: Any, where: str) -> StepForward:
    if raw is None:
        return StepForward()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    _warn_unknown(raw, _KNOWN_FORWARD_KEYS, where)
    jumps = _parse_name_map(raw.get("jump"), f"{where}.jump")
    redirects = _parse_name_map(raw.get("redirect"), f"{where}.redirect")
    backs = _parse_step_names(raw.get("back"), f"{where}.back")
    rebacks = _parse_step_names(raw.get("reback"), f"{where}.reback")
    for field, names in (("back", backs), ("reback", rebacks)):
        if len(set(names)) != len(names):
            raise RecipeError(f"{where}.{field} 里有重复的步骤")
    clash = {src for src, _ in jumps} & {src for src, _ in redirects}
    if clash:
        raise RecipeError(
            f"{where}: {', '.join(sorted(clash))} 同时出现在 jump 和 redirect 里，跳转冲突"
        )
    return StepForward(jump=jumps, redirect=redirects, back=backs, reback=rebacks)


def _parse_params(raw: Any, where: str) -> tuple[tuple[str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是 {{参数名: 值}} 对象")
    for key in raw:
        if not isinstance(key, str) or not key:
            raise RecipeError(f"{where} 的参数名必须是非空字符串")
    return tuple(raw.items())


def _parse_invoke(raw: Any, where: str) -> StepInvoke | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        if not raw:
            raise RecipeError(f"{where} 必须是非空步骤名")
        return StepInvoke(raw)
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是步骤名或 {{step: ..., params: ...}} 对象")
    _warn_unknown(raw, _KNOWN_INVOKE_KEYS, where)
    step = raw.get("step")
    if not isinstance(step, str) or not step:
        raise RecipeError(f"{where}.step 必须是非空步骤名")
    return StepInvoke(step, _parse_params(raw.get("params"), f"{where}.params"))


def _parse_action(raw: Any, where: str) -> StepAction | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是 {{jump: ...}} 或 {{invoke: ...}} 对象")
    _warn_unknown(raw, _KNOWN_ACTION_KEYS, where)
    jump = raw.get("jump")
    invoke = raw.get("invoke")
    if (jump is None) == (invoke is None):
        raise RecipeError(f"{where} 必须且只能有 jump 或 invoke 之一")
    if jump is not None:
        name = _parse_step_name(jump, f"{where}.jump")
        assert name is not None
        return StepAction(jump=name)
    return StepAction(invoke=_parse_invoke(invoke, f"{where}.invoke"))


def _parse_trigger(raw: Any, where: str) -> StepTrigger:
    if raw is None:
        return StepTrigger()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    _warn_unknown(raw, _KNOWN_TRIGGER_KEYS, where)
    return StepTrigger(
        success=_parse_action(raw.get("success"), f"{where}.success"),
        error=_parse_action(raw.get("error"), f"{where}.error"),
    )


def _parse_switch(raw: Any, where: str) -> StepSwitch | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    _warn_unknown(raw, _KNOWN_SWITCH_KEYS, where)
    if "selector" not in raw:
        raise RecipeError(f"{where}.selector 必填")
    selector = raw["selector"]
    if isinstance(selector, dict):
        if not is_value_ref(selector):
            raise RecipeError(
                f"{where}.selector 的对象形式必须是 data/params/global 引用"
            )
        selector = _parse_ref(selector, f"{where}.selector")
    elif not _run_scalar(selector):
        raise RecipeError(
            f"{where}.selector 必须是字符串、数字或 data/params/global 引用"
        )
    cases_raw = raw.get("case")
    if cases_raw is None:
        cases_raw = {}
    if not isinstance(cases_raw, dict):
        raise RecipeError(f"{where}.case 必须是 {{值: 动作}} 对象")
    cases: list[tuple[str, StepAction]] = []
    for key, action_raw in cases_raw.items():
        if not isinstance(key, str) or not key:
            raise RecipeError(f"{where}.case 的键必须是非空字符串")
        action = _parse_action(action_raw, f"{where}.case[{key!r}]")
        assert action is not None
        cases.append((key, action))
    return StepSwitch(selector=selector, cases=tuple(cases))


def _parse_steps(raw: Any, where: str) -> tuple[Step, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    steps: list[Step] = []
    for name, body in raw.items():
        step_where = f"{where}.{name}"
        if not isinstance(body, dict):
            raise RecipeError(f"{step_where} 必须是对象")
        _warn_unknown(body, _KNOWN_STEP_KEYS, step_where)
        linkup = _parse_step_names(body.get("linkup"), f"{step_where}.linkup")
        if name in linkup:
            raise RecipeError(f"{step_where}.linkup 不能联动自己")
        if len(set(linkup)) != len(linkup):
            raise RecipeError(f"{step_where}.linkup 里有重复的步骤")
        system = _optional_str(body.get("system"), f"{step_where}.system")
        steps.append(
            Step(
                name=name,
                run=_parse_run(body.get("run"), f"{step_where}.run"),
                call=_parse_call(body.get("call"), f"{step_where}.call"),
                execs=_parse_exec(body.get("exec"), f"{step_where}.exec"),
                evals=_parse_eval(body.get("eval"), f"{step_where}.eval"),
                env=_parse_env_block(body.get("env"), f"{step_where}.env") or (),
                area=_parse_env_block(body.get("area"), f"{step_where}.area"),
                skip=_parse_bool(body.get("skip"), f"{step_where}.skip"),
                errskip=_parse_level(
                    body.get("errskip"),
                    f"{step_where}.errskip",
                    STEP_ERR_LEVELS,
                    DEFAULT_STEP_ERRSKIP,
                ),
                linkup=linkup,
                jump=_parse_step_name(body.get("jump"), f"{step_where}.jump"),
                next=_parse_next(body.get("next"), f"{step_where}.next", "next" in body),
                forward=_parse_forward(
                    body.get("forward"), f"{step_where}.forward"
                ),
                switch=_parse_switch(body.get("switch"), f"{step_where}.switch"),
                trigger=_parse_trigger(body.get("trigger"), f"{step_where}.trigger"),
                invoke=_parse_invoke(body.get("invoke"), f"{step_where}.invoke"),
                system=system,
                expression=_parse_expression(body.get("expression"), f"{step_where}.expression"),
            )
        )
    return tuple(steps)


def _parse_jobs(raw: Any, where: str) -> tuple[Job, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise RecipeError(f"{where} 必须是对象")
    jobs: list[Job] = []
    for name, body in raw.items():
        job_where = f"{where}.{name}"
        if not isinstance(body, dict):
            raise RecipeError(f"{job_where} 必须是对象")
        _warn_unknown(body, _KNOWN_JOB_KEYS, job_where)
        system = body.get("system")
        if system is not None and not isinstance(system, str):
            raise RecipeError(f"{job_where}.system 必须是字符串")
        linkup = _parse_job_linkup(body.get("linkup"), f"{job_where}.linkup")
        if name in linkup:
            raise RecipeError(f"{job_where}.linkup 不能联动自己")
        if len(set(linkup)) != len(linkup):
            raise RecipeError(f"{job_where}.linkup 里有重复的作业")
        jobs.append(
            Job(
                name=name,
                system=system or None,
                env=_parse_env_block(body.get("env"), f"{job_where}.env") or (),
                area=_parse_env_block(body.get("area"), f"{job_where}.area"),
                steps=_parse_steps(body.get("steps"), f"{job_where}.steps"),
                skip=_parse_bool(body.get("skip"), f"{job_where}.skip"),
                linkup=linkup,
                errskip=_parse_level(
                    body.get("errskip"),
                    f"{job_where}.errskip",
                    JOB_ERR_LEVELS,
                    DEFAULT_JOB_ERRSKIP,
                ),
                expression=_parse_expression(body.get("expression"), f"{job_where}.expression"),
            )
        )
    names = {job.name for job in jobs}
    for job in jobs:
        for target in job.linkup:
            if target not in names:
                raise RecipeError(f"jobs.{job.name}.linkup 联动的作业 {target!r} 不存在")
    return tuple(jobs)


def _parse_recipe(path: Path, raw: dict) -> Recipe:
    _warn_unknown(raw, _KNOWN_TOP_KEYS, str(path))
    return Recipe(
        path=path,
        clone=_parse_clone(raw.get("clone"), "clone"),
        fetches=_parse_fetch(raw.get("fetch"), "fetch"),
        downloads=_parse_download(raw.get("download"), "download"),
        unzips=_parse_unzip(raw.get("unzip"), "unzip"),
        unpacks=_parse_unpack(raw.get("unpack"), "unpack"),
        pulls=_parse_pull(raw.get("pull"), "pull"),
        env=_parse_env_block(raw.get("env"), "env") or (),
        area=_parse_env_block(raw.get("area"), "area"),
        data=tuple(raw.get("data") or ()),
        jobs=_parse_jobs(raw.get("jobs"), "jobs"),
        expression=_parse_expression(raw.get("expression"), "expression"),
    )


def _merge_env(base: dict[str, str], entries: tuple[EnvEntry, ...], system: str) -> dict[str, str]:
    """把匹配当前系统的环境项覆盖合并进 ``base``（原地修改并返回）。"""
    for entry in entries:
        if entry.matches(system):
            base[entry.key] = entry.value
    return base


def _apply_env_level(
    base: dict[str, str],
    env: tuple[EnvEntry, ...],
    area: tuple[EnvEntry, ...] | None,
    system: str,
) -> dict[str, str]:
    """在 ``base``（从上层继承的环境）之上叠加一层的 env/area。

    每一层的逻辑都一样，只是层数不同：

    * 该层写了 ``area``：强制覆盖继承下来的 ``base`` 以及同层的 ``env``，只保留
      自身 area（空 area 也是一条覆盖线，会把环境清空）；
    * 该层没写 ``area``：把该层 ``env`` 覆盖合并进 ``base``（同 key 覆盖、异 key 合并）。
    """
    if area is not None:
        return _merge_env({}, area, system)
    return _merge_env(base, env, system)


def resolve_step_env(
    recipe: Recipe,
    job: Job,
    step: Step,
    system: str,
    inherited: dict[str, str] | None = None,
) -> dict[str, str]:
    """计算一个步骤最终生效的环境变量。

    从上层继承的环境起底（顶层配方为空；被 ``call`` 调用的子配方默认继承调用方
    步骤的环境），再依次叠加配方级、作业级、步骤级。每一级的逻辑完全相同::

    * 该级写了 ``area``：强制覆盖继承下来的结果以及同级的 ``env``，只保留自身 area；
    * 该级没写 ``area``：把同级 ``env`` 覆盖合并到当前结果上（同 key 覆盖、异 key 合并）。

    因此上层如果用了 ``area``，从它继承下来的 area 仍可被下层的 ``env`` 修改。
    同一个块内重复的 key，后出现的覆盖先出现的。返回 ``key -> value`` 字典。
    """
    result = dict(inherited) if inherited else {}
    result = _apply_env_level(result, recipe.env, recipe.area, system)
    result = _apply_env_level(result, job.env, job.area, system)
    result = _apply_env_level(result, step.env, step.area, system)
    return result
