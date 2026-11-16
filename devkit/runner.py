"""配方执行引擎: clone -> fetch/download/unzip/unpack/pull -> jobs 工作流。

工作目录约定:

* ``--workdir``（默认 ``./.devkit``）是工作区根目录；每个配方都有自己的工作目录
  ``<workdir>/<配方相对顶层配方目录的路径>``（``build.json`` -> ``.devkit/build``，
  ``sub/child.json`` -> ``.devkit/sub/child``），``run`` 里的指令在这里执行，
  ``download``、``unzip``、``unpack`` 也都落到这里；
* ``fetch`` 与 ``download`` 行为一致，但下载到配方所在目录；
* ``pull`` 与 ``unpack`` 行为一致，但 ``.dkcache`` 与解压结果都在配方所在目录，
  且 ``extract`` 默认值为 ``true``；
* 配方若自带 clone，克隆结果落在自己的工作目录下的 ``workspace`` 子目录；
* zip 文件按"配方目录 -> 克隆的 workspace 子目录 -> 配方工作目录"的顺序查找；
* ``unpack`` 的 zip 先下载到 ``<配方工作目录>/.dkcache`` 缓存，再解压释放到配方工作目录。

执行顺序与步骤控制:

* 固定顺序: ``clone`` 克隆 -> ``fetch``（按列表顺序）-> ``download``（按列表顺序）
  -> ``unzip``（按列表顺序）-> ``unpack``（按列表顺序）-> ``pull``（按列表顺序）
  -> ``jobs``（按声明顺序逐个执行），没有集中式编排；
* 步骤默认按声明顺序执行，控制字段（``skip``/``errskip``/``linkup``/``jump``/``next``/
  ``forward``）的语义见 ``devkit.recipe`` 的说明；失败等级 ``errskip``（``crash``/``stop``/
  ``proceed``/``skip``，缺省 ``stop``）决定失败的爆炸半径；
* ``linkup`` 会把发起联动的步骤和被联动的步骤并发执行；联动组里任何一个步骤失败，
  按发起联动的那个步骤的 ``errskip`` 处理：``proceed`` 时联动的步骤继续跑完，
  ``skip``/``stop``/``crash`` 时整个组一起被终止；
* 作业也有 ``skip``/``linkup``/``errskip``：``skip:true`` 的作业顺序走到时跳过（被
  ``next``/``linkup`` 指到时仍执行），``linkup`` 把发起联动的作业和被联动的作业并发
  执行；作业失败按 ``errskip``（``crash``/``proceed``/``skip``，缺省 ``proceed``）处理；
* 被 errskip 处理掉的失败会让整个构建最终以非 0 退出码结束（``RecipeRunner.failed``）；
* 联动期间子进程的 stdin 不是终端而是空行文件：只要有并发子进程读 stdin
  （说明它是交互式的），立刻杀掉整个联动组并报错，逼开发者把交互式程序单独串行执行。
"""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from loguru import logger

from devkit import guard
from devkit.dl import download_one
from devkit.errors import (
    ExpressionError,
    InteractiveInputError,
    JobStop,
    RecipeError,
    StepError,
)
from devkit.expr import (
    get_builtin_namespace,
    get_effective_expression,
    has_expression,
    should_eval_expression,
    substitute_expression,
    substitute_in_value,
)
from devkit.git import ensure_clone
from devkit.recipe import (
    JOB_ERR_CRASH,
    JOB_ERR_PROCEED,
    JOB_ERR_SKIP,
    NEXT_JOB,
    RECIPE_NAMES,
    STEP_ERR_CRASH,
    STEP_ERR_PROCEED,
    STEP_ERR_STOP,
    EnvEntry,
    Job,
    Recipe,
    Step,
    StepAction,
    StepInvoke,
    StepSwitch,
    is_value_ref,
    load_recipe,
    resolve_recipe_path,
)
from devkit.system import detect_system
from devkit.unpack import unpack_one
from devkit.unzip import unzip_one

#: 默认工作区根目录；每个配方在其中拥有自己的子目录
DEFAULT_WORKDIR = Path(".devkit")
#: 默认下载目录（保留兼容名，实际等同于工作区根目录）
DEFAULT_DOWNLOAD_DIR = Path(".devkit")

#: 克隆结果落在工作区下的这个子目录里
_CLONE_SUBDIR = "workspace"

#: 并发执行时让子进程脱离控制台输入：交互式程序会直接报错而不是卡住（仅 Windows）
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0

#: exec/eval 需要临时切换进程 cwd；联动步骤并发时用这把锁串行化切换。
_PYTHON_CWD_LOCK = threading.Lock()

#: invoke 的最大嵌套层数（防止自调用/互相调用无限递归）
_MAX_INVOKE_DEPTH = 64


class _LiteralNamespace(dict):
    """selector 表达式用的命名空间: 未知的裸名字当作字面字符串。

    例如 ``"selector": "hello"`` 会得到字符串 ``"hello"``，而 ``"1 + 1"`` 仍然是
    正常的 Python 表达式。内置名字（``len`` 等）和 dunder 名字保持正常解析。
    """

    def __missing__(self, key: str) -> Any:
        if key.startswith("__") or hasattr(builtins, key):
            raise KeyError(key)
        return key


def _quote(text: str) -> str:
    return f'"{text}"' if " " in text else text


class RecipeRunner:
    """按配方执行构建工作流。"""

    def __init__(
        self,
        workdir: Path | str,
        system: str | None = None,
        *,
        dry_run: bool = False,
        jobs: Sequence[str] | None = None,
    ) -> None:
        self.workdir = Path(workdir).expanduser().resolve()
        #: 兼容旧属性；实际下载/解压目录按配方各自的工作目录计算
        self.download_dir = self.workdir
        #: 顶层配方所在目录，用于计算各配方工作目录的相对路径
        self._root_dir: Path | None = None
        self.system = system or detect_system()
        self.dry_run = dry_run
        self.job_filter = set(jobs) if jobs else None
        #: 是否有失败被 errskip 策略处理掉（构建最终仍以非 0 退出码结束）
        self.failed = False
        #: 作业 system 表达式的求值缓存（避免同一次构建里重复求值）
        self._job_system_cache: dict[tuple[Path, str], Any] = {}

    # ------------------------------------------------------------------ 入口

    def run(self, recipe_path: Path | str) -> None:
        """执行一个配方（顶层调用）。"""
        path = resolve_recipe_path(recipe_path).resolve()
        self._root_dir = path.parent
        self._run_recipe(
            path,
            globals_={},
            stack=(),
            top=True,
            env=None,
        )

    def _get_expr_ns(self, recipe: Recipe):
        return get_builtin_namespace(
            recipe.path, self.system, self._recipe_workdir(recipe)
        )

    def _effective_expr(self, recipe: Recipe, job: Job | None = None, step: Step | None = None):
        return get_effective_expression(
            recipe.expression,
            job.expression if job is not None else None,
            step.expression if step is not None else None,
        )

    def _job_system(self, recipe: Recipe, job: Job) -> Any:
        """作业的 system 过滤值；表达式只求值一次并缓存。"""
        key = (recipe.path, job.name)
        if key not in self._job_system_cache:
            system = job.system
            if isinstance(system, str) and has_expression(system):
                system = self._eval_value(system, recipe, job, None, "system")
            self._job_system_cache[key] = system
        return self._job_system_cache[key]

    def _eval_value(
        self,
        value: Any,
        recipe: Recipe,
        job: Job | None = None,
        step: Step | None = None,
        feature: str = "",
    ) -> Any:
        """按生效的 expression 配置递归替换值中的表达式。"""
        if not should_eval_expression(self._effective_expr(recipe, job, step), feature):
            return value
        return substitute_in_value(value, self._get_expr_ns(recipe), True)

    def _eval_systems(
        self, systems: tuple[str, ...] | None, ns: dict[str, Any]
    ) -> tuple[str, ...] | None:
        """替换 system 过滤项里的表达式；结果可以是单个字符串或字符串列表。"""
        if not systems:
            return systems
        result: list[str] = []
        for value in systems:
            if not has_expression(value):
                result.append(value)
                continue
            evaluated = substitute_expression(value, ns)
            if isinstance(evaluated, (list, tuple)):
                result.extend(str(item) for item in evaluated)
            else:
                result.append(str(evaluated))
        return tuple(result)

    def _eval_env_entries(
        self,
        entries: tuple[EnvEntry, ...],
        recipe: Recipe,
        effective,
        feature: str,
    ) -> tuple[EnvEntry, ...]:
        """替换 env/area 项的 value（以及可选的 system 过滤）；值统一转成字符串。"""
        eval_value = should_eval_expression(effective, feature)
        eval_system = should_eval_expression(effective, "system")
        if not entries or not (eval_value or eval_system):
            return entries
        ns = self._get_expr_ns(recipe)
        result: list[EnvEntry] = []
        for entry in entries:
            systems = entry.systems
            if eval_system and systems is not None:
                systems = self._eval_systems(systems, ns)
            value = entry.value
            # 只对当前系统生效的项求值；给其他系统准备的表达式不应影响本次构建。
            if (
                eval_value
                and (systems is None or self.system in systems)
                and has_expression(value)
            ):
                value = str(substitute_expression(value, ns))
            result.append(replace(entry, value=value, systems=systems))
        return tuple(result)

    def _resolve_env(
        self,
        recipe: Recipe,
        job: Job,
        step: Step,
        inherited: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """按配方 -> 作业 -> 步骤逐级叠加 env/area。

        表达式按"当前步骤最终生效的 expression 配置"求值，因此上层开启的表达式
        可以被下层的 ``false`` 关闭，下层也能重新开启。
        """
        effective = self._effective_expr(recipe, job, step)
        result = dict(inherited) if inherited else {}
        for env, area in (
            (recipe.env, recipe.area),
            (job.env, job.area),
            (step.env, step.area),
        ):
            env = self._eval_env_entries(env, recipe, effective, "env")
            if area is not None:
                area = self._eval_env_entries(area, recipe, effective, "area")
                result = self._merge_env({}, area)
            else:
                result = self._merge_env(result, env)
        return result

    def _eval_str(self, value: str, ns: dict[str, Any]) -> str:
        if not has_expression(value):
            return value
        return str(substitute_expression(value, ns))

    def _merge_env(
        self, base: dict[str, str], entries: tuple[EnvEntry, ...]
    ) -> dict[str, str]:
        for entry in entries:
            if entry.matches(self.system):
                base[entry.key] = entry.value
        return base

    # ----------------------------------------------------------------- 配方

    def prepare_develop(self, recipe_path: Path | str) -> tuple[Recipe, Path]:
        """执行配方的非 jobs 部分（clone/fetch/download/unzip/unpack/pull）。

        返回解析后的配方和工作区目录；终端本身由 ``devkit.develop`` 负责。
        """
        path = resolve_recipe_path(recipe_path).resolve()
        self._root_dir = path.parent
        recipe = load_recipe(path)
        logger.info("== 配方: {}", recipe.path)
        cwd = self._prepare(recipe)
        if recipe.clone is not None:
            self._clone(recipe, cwd)
        self._run_fetches(recipe)
        self._run_downloads(recipe, cwd)
        self._run_unzips(recipe, cwd)
        self._run_unpacks(recipe, cwd)
        self._run_pulls(recipe)
        return recipe, cwd

    prepare_devlop = prepare_develop

    def develop_env(self, recipe: Recipe) -> dict[str, str]:
        """只计算配方级（全局）环境；作业/步骤级环境不参与。"""
        effective = self._effective_expr(recipe)
        if recipe.area is not None:
            area = self._eval_env_entries(recipe.area, recipe, effective, "area")
            return self._merge_env({}, area)
        env = self._eval_env_entries(recipe.env, recipe, effective, "env")
        return self._merge_env({}, env)

    devlop_env = develop_env

    def run_develop_line(
        self,
        line: str,
        *,
        recipe: Recipe,
        cwd: Path,
        env: dict[str, str] | None = None,
    ) -> None:
        """执行 develop 输入的一行命令，走与 run 步骤相同的执行路径。"""
        if env is None:
            env = self.develop_env(recipe)
        step = Step(name="develop", run=((line,),))
        job = Job(name="develop")
        effective = self._effective_expr(recipe, job, step)
        if should_eval_expression(effective, "run"):
            line = str(substitute_in_value(line, self._get_expr_ns(recipe), True))
        self._exec_shell(
            line,
            cwd=cwd,
            recipe=recipe,
            step=step,
            env=dict(env) if env else None,
            announce=False,
        )

    run_devlop_line = run_develop_line

    def _run_recipe(
        self,
        path: Path,
        *,
        globals_: dict[str, Any] | None,
        stack: tuple[Path, ...],
        top: bool,
        env: dict[str, str] | None = None,
    ) -> None:
        path = path.resolve()
        if path in stack:
            chain = " -> ".join(p.name for p in stack + (path,))
            raise RecipeError(f"配方循环调用: {chain}")

        recipe = load_recipe(path)
        logger.info("== 配方: {}", recipe.path)

        cwd = self._prepare(recipe)
        # data 只作为常量数据；call 参数通过单独的 globals_ 传递。
        data = list(recipe.data)
        data = self._eval_value(data, recipe, feature="data")

        self._run_works(
            recipe,
            data=data,
            globals_=globals_ or {},
            cwd=cwd,
            stack=stack,
            top=top,
            env=env,
        )

    def _recipe_workdir(self, recipe: Recipe) -> Path:
        """计算配方自己的工作目录: ``<workdir>/<相对顶层配方目录的路径>``。

        ``build.json`` -> ``<workdir>/build``；``sub/child.json`` ->
        ``<workdir>/sub/child``。若配方不在顶层配方目录之下（例如 call 到兄弟
        目录），退化为 ``<父目录名>/<文件名>``，避免绝对路径泄漏进工作区。
        """
        rel: Path
        root = self._root_dir
        if root is not None:
            try:
                rel = recipe.path.relative_to(root)
            except ValueError:
                rel = Path(recipe.path.parent.name) / recipe.path.stem
            else:
                rel = rel.with_suffix("")
                if not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
                    rel = Path(recipe.path.parent.name) / recipe.path.stem
        else:
            rel = Path(recipe.path.stem)
        return self.workdir / rel

    def _prepare(self, recipe: Recipe) -> Path:
        """计算并创建该配方自己的工作目录。"""
        cwd = self._recipe_workdir(recipe)
        cwd.mkdir(parents=True, exist_ok=True)
        return cwd

    # ------------------------------------------------------------- 顶层工作

    def _run_works(
        self,
        recipe: Recipe,
        *,
        data: list[Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        top: bool,
        env: dict[str, str] | None = None,
    ) -> None:
        """固定顺序: 克隆 -> fetch -> 下载 -> 解压 -> 下载解压 -> pull -> 工作流。"""
        if recipe.clone is not None:
            self._clone(recipe, cwd)
        self._run_fetches(recipe)
        self._run_downloads(recipe, cwd)
        self._run_unzips(recipe, cwd)
        self._run_unpacks(recipe, cwd)
        self._run_pulls(recipe)
        self._run_jobs(
            recipe, data=data, globals_=globals_, cwd=cwd, stack=stack, top=top, env=env
        )

    def _clone(self, recipe: Recipe, cwd: Path) -> None:
        assert recipe.clone is not None
        clone = recipe.clone
        if should_eval_expression(self._effective_expr(recipe), "clone"):
            ns = self._get_expr_ns(recipe)
            clone = replace(
                clone,
                repo=self._eval_str(clone.repo, ns),
                branch=(
                    self._eval_str(clone.branch, ns)
                    if clone.branch is not None
                    else None
                ),
                commit=(
                    self._eval_str(clone.commit, ns)
                    if clone.commit is not None
                    else None
                ),
            )
        target = cwd / _CLONE_SUBDIR
        if self.dry_run:
            logger.info("dry-run: 跳过克隆 {} -> {}", clone.repo, target)
            return
        ensure_clone(clone, target)

    def _eval_specs(self, specs, recipe: Recipe, feature: str, field: str):
        """替换 fetch/download/unzip/unpack/pull 项的 url/file 与 system 过滤。"""
        effective = self._effective_expr(recipe)
        eval_value = should_eval_expression(effective, feature)
        eval_system = should_eval_expression(effective, "system")
        if not specs or not (eval_value or eval_system):
            return specs
        ns = self._get_expr_ns(recipe)
        result = []
        for spec in specs:
            systems = spec.systems
            if eval_system and systems is not None:
                systems = self._eval_systems(systems, ns)
            value = getattr(spec, field)
            if (
                eval_value
                and (systems is None or self.system in systems)
                and has_expression(value)
            ):
                value = self._eval_str(value, ns)
            result.append(replace(spec, **{field: value, "systems": systems}))
        return tuple(result)

    def _run_fetches(self, recipe: Recipe) -> None:
        specs = self._eval_specs(recipe.fetches, recipe, "fetch", "url")
        for spec in specs:
            download_one(spec, recipe.dir, self.system, dry_run=self.dry_run)

    def _run_downloads(self, recipe: Recipe, cwd: Path) -> None:
        specs = self._eval_specs(recipe.downloads, recipe, "download", "url")
        for spec in specs:
            download_one(spec, cwd, self.system, dry_run=self.dry_run)

    def _run_unzips(self, recipe: Recipe, cwd: Path) -> None:
        specs = self._eval_specs(recipe.unzips, recipe, "unzip", "file")
        bases = (recipe.dir, cwd / _CLONE_SUBDIR, cwd)
        for spec in specs:
            unzip_one(spec, bases, cwd, self.system, dry_run=self.dry_run)

    def _run_unpacks(self, recipe: Recipe, cwd: Path) -> None:
        specs = self._eval_specs(recipe.unpacks, recipe, "unpack", "url")
        for spec in specs:
            unpack_one(spec, cwd, self.system, dry_run=self.dry_run)

    def _run_pulls(self, recipe: Recipe) -> None:
        specs = self._eval_specs(recipe.pulls, recipe, "pull", "url")
        for spec in specs:
            unpack_one(spec, recipe.dir, self.system, dry_run=self.dry_run)

    def _run_step_python(
        self,
        step: Step,
        *,
        recipe: Recipe,
        cwd: Path,
    ) -> None:
        """执行步骤里的 ``exec`` 脚本和 ``eval`` 表达式（每个调用各自独立命名空间）。"""
        if not step.execs and not step.evals:
            return
        if self.dry_run:
            for index, script in enumerate(step.execs, 1):
                logger.info(
                    "dry-run: 跳过步骤 {} 的 exec[{}] ({} 行)", step.name, index, len(script)
                )
            for index, expr in enumerate(step.evals, 1):
                logger.info("dry-run: 跳过步骤 {} 的 eval[{}]: {}", step.name, index, expr)
            return

        # os.chdir 是进程级的：联动步骤并发执行时，必须把切换目录这一段串行化。
        with _PYTHON_CWD_LOCK:
            previous = os.getcwd()
            os.chdir(cwd)
            try:
                for index, script in enumerate(step.execs, 1):
                    source = "\n".join(script)
                    logger.info("  > exec[{}] ({} 行)", index, len(script))
                    logger.debug("{}", source)
                    try:
                        # 每个脚本都是独立的 exec() 调用，命名空间互不共享。
                        ns = self._get_expr_ns(recipe)
                        builtins.exec(source, ns, ns)
                    except (Exception, SystemExit) as exc:
                        logger.error(
                            "步骤 {} exec[{}] 执行失败:\n{}", step.name, index,
                            traceback.format_exc(),
                        )
                        raise StepError(
                            f"{recipe.path.name} 步骤 {step.name} exec[{index}] "
                            f"执行失败: {exc!r}"
                        ) from None
                for index, expr in enumerate(step.evals, 1):
                    logger.info("  > eval[{}]: {}", index, expr)
                    try:
                        # 每个表达式也是独立的 eval() 调用，命名空间互不共享。
                        ns = self._get_expr_ns(recipe)
                        result = builtins.eval(expr, ns, ns)
                    except (Exception, SystemExit) as exc:
                        logger.error(
                            "步骤 {} eval[{}] 求值失败:\n{}", step.name, index,
                            traceback.format_exc(),
                        )
                        raise StepError(
                            f"{recipe.path.name} 步骤 {step.name} eval[{index}] "
                            f"求值失败: {exc!r}"
                        ) from None
                    logger.debug("  < eval[{}] = {!r}", index, result)
            finally:
                os.chdir(previous)

    # ------------------------------------------------------------------ job

    def _run_jobs(
        self,
        recipe: Recipe,
        *,
        data: list[Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        top: bool,
        env: dict[str, str] | None = None,
    ) -> None:
        """按声明顺序执行作业；``next`` 可以跳到别的作业，``linkup`` 可以并发联动。"""
        jobs = list(recipe.jobs)
        index_of = {job.name: pos for pos, job in enumerate(jobs)}
        by_name = {job.name: job for job in jobs}
        cursor = 0
        explicit = False  # 是不是被 next 明确指过来的（是的话 skip 不生效）
        while cursor < len(jobs):
            job = jobs[cursor]
            if job.skip and not explicit:
                logger.info("-- 跳过工作流 {} (skip)", job.name)
                cursor += 1
                continue
            explicit = False
            if top and self.job_filter is not None and job.name not in self.job_filter:
                logger.info("-- 跳过工作流 {} (未被 --job 选中)", job.name)
                cursor += 1
                continue
            job_system = self._job_system(recipe, job)
            if job_system is not None and job_system != self.system:
                logger.info("-- 跳过工作流 {} (需要系统 {}，当前 {})", job.name, job_system, self.system)
                cursor += 1
                continue
            linked = [by_name[name] for name in job.linkup]
            target = self._run_job_group(
                job,
                linked,
                recipe=recipe,
                data=data,
                globals_=globals_,
                cwd=cwd,
                stack=stack,
                job_names=set(index_of),
                env=env,
            )
            if target is None:
                cursor += 1
                continue
            pos = index_of.get(target)
            if pos is None:
                raise RecipeError(
                    f"{recipe.path.name} 工作流 {job.name}: next 指向的作业 {target!r} 不存在"
                )
            logger.info("> 切换到工作流 {}", target)
            cursor = pos
            explicit = True

    def _run_job_group(
        self,
        job: Job,
        linked: list[Job],
        *,
        recipe: Recipe,
        data: list[Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        job_names: set[str],
        env: dict[str, str] | None = None,
    ) -> str | None:
        """执行一个作业；有 linkup 时和联动的作业并发执行。

        失败时按发起联动的作业的 ``errskip`` 收场（缺省 proceed）：
        ``crash`` 中止整个构建，``proceed`` 让联动的作业跑完再继续，
        ``skip`` 强行终止整个联动组。
        返回发起联动的作业的 next 目标（被联动的作业的 next 不生效）。
        """
        if not linked:
            try:
                return self._run_job(
                    job,
                    recipe=recipe,
                    data=data,
                    globals_=globals_,
                    cwd=cwd,
                    stack=stack,
                    job_names=job_names,
                    env=env,
                )
            except JobStop as exc:
                return self._handle_job_failure(job, exc, recipe=recipe)

        members = [job, *linked]
        names = ", ".join(member.name for member in members)
        logger.info("  || 联动运行作业: {}", names)

        results: dict[str, str | None] = {}
        failures: list[tuple[Job, BaseException]] = []
        with guard.guarded() as stdin_guard:
            with ThreadPoolExecutor(max_workers=len(members)) as pool:
                futures = {
                    pool.submit(
                        self._run_job,
                        member,
                        recipe=recipe,
                        data=data,
                        globals_=globals_,
                        cwd=cwd,
                        stack=stack,
                        job_names=job_names,
                        env=env,
                    ): member
                    for member in members
                }
                for future in as_completed(futures):
                    member = futures[future]
                    try:
                        results[member.name] = future.result()
                    except BaseException as exc:  # noqa: BLE001
                        failures.append((member, exc))
                        if job.errskip != JOB_ERR_PROCEED:
                            stdin_guard.kill_all()  # 联动组一起失败

        if stdin_guard.hit is not None:
            raise InteractiveInputError(
                f"{recipe.path.name} 联动组 {names}: 期间 {stdin_guard.hit} 读了 stdin，"
                "并发运行期间不许交互式程序，请把它单独串行执行（不要和别的作业联动）"
            )
        if failures:
            # 表达式错误优先级最高，不能被其他成员的普通失败掩盖。
            for _member, exc in failures:
                if isinstance(exc, ExpressionError):
                    return self._handle_job_failure(job, exc, recipe=recipe)
            for member, exc in failures:  # 优先抛发起联动的作业的异常
                if member is job:
                    return self._handle_job_failure(job, exc, recipe=recipe)
            return self._handle_job_failure(job, failures[0][1], recipe=recipe)
        return results.get(job.name)

    def _handle_job_failure(self, job: Job, exc: BaseException, *, recipe: Recipe) -> None:
        """作业失败后按 ``job.errskip`` 收场；``proceed``/``skip`` 返回 None 继续下一个作业。"""
        if isinstance(exc, ExpressionError):
            # 表达式错误必须强制终止整个工作流，不能被 errskip 吞掉。
            logger.error("作业 {} 表达式求值失败，终止整个构建", job.name)
            raise exc
        if job.errskip == JOB_ERR_CRASH:
            logger.error("作业 {} 失败 (errskip:crash): {}", job.name, exc)
            raise exc.cause if isinstance(exc, JobStop) else exc
        self.failed = True
        if job.errskip == JOB_ERR_SKIP:
            logger.error("作业 {} 失败 (errskip:skip): 终止它和联动的作业，继续下一个作业", job.name)
        else:
            logger.error(
                "作业 {} 失败 (errskip:{}): 停止它，联动的作业跑完后继续下一个作业",
                job.name,
                job.errskip,
            )
        return None

    def _run_job(
        self,
        job: Job,
        *,
        recipe: Recipe,
        data: list[Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        job_names: set[str],
        env: dict[str, str] | None = None,
    ) -> str | None:
        """执行一个作业，返回要跳转到的作业名（None 表示继续下一个作业）。"""
        job_system = self._job_system(recipe, job)
        if job_system is not None and job_system != self.system:
            logger.info("-- 跳过工作流 {} (需要系统 {}，当前 {})", job.name, job_system, self.system)
            return None
        logger.info("-- 工作流: {}", job.name)
        steps = list(job.steps)
        index_of = {step.name: pos for pos, step in enumerate(steps)}
        jumps, redirects = self._flow_tables(
            steps, index_of, job_names, where=f"{recipe.path.name} 工作流 {job.name}"
        )

        result = self._run_frames(
            steps,
            index_of,
            jumps,
            redirects,
            0,
            single=False,
            params={},
            recipe=recipe,
            job=job,
            data=data,
            globals_=globals_,
            cwd=cwd,
            stack=stack,
            env=env,
            depth=0,
        )
        if result == NEXT_JOB:
            return None
        if result is not None:
            return result
        logger.info("-- 工作流 {} 完成", job.name)
        return None

    def _run_frames(
        self,
        steps: list[Step],
        index_of: dict[str, int],
        jumps: dict[str, str],
        redirects: dict[str, str],
        start: int,
        *,
        single: bool,
        params: dict[str, Any],
        recipe: Recipe,
        job: Job,
        data: list[Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        env: dict[str, str] | None,
        depth: int,
    ) -> str | None:
        """执行一段步骤流；``single`` 为真时表示这是一个 invoke 子帧。

        invoke 子帧执行完目标步骤（以及它显式跳转到的后续步骤）后返回，调用方
        继续执行自己的下一步。返回 ``None`` 表示正常结束，``NEXT_JOB`` 表示结束
        当前作业，其他字符串表示切换到该作业。
        """
        if depth > _MAX_INVOKE_DEPTH:
            raise RecipeError(
                f"{recipe.path.name} 工作流 {job.name}: invoke 嵌套超过 {_MAX_INVOKE_DEPTH} 层"
            )

        cursor = start
        explicit = single  # invoke 指到的步骤即使 skip:true 也要执行
        while 0 <= cursor < len(steps):
            step = steps[cursor]
            redirect = redirects.get(step.name)
            if redirect is not None:
                logger.info("  > 重定向 {} -> {}", step.name, redirect)
                cursor = index_of[redirect]
                explicit = True
                continue
            if step.skip and not explicit:
                logger.info("  - 跳过步骤 {}", step.name)
                cursor += 1
                continue
            explicit = False
            step_system = step.system
            if isinstance(step_system, str) and has_expression(step_system):
                step_system = self._eval_value(step_system, recipe, job, step, "system")
                if isinstance(step_system, str) and step_system != self.system:
                    logger.info("  - 跳过步骤 {} (需要系统 {}，当前 {})", step.name, step_system, self.system)
                    cursor += 1
                    continue
            elif isinstance(step.system, str) and step.system != self.system:
                logger.info("  - 跳过步骤 {} (需要系统 {}，当前 {})", step.name, step.system, self.system)
                cursor += 1
                continue

            linked = [steps[index_of[name]] for name in step.linkup]
            kind, value = self._execute_step(
                step,
                linked=linked,
                recipe=recipe,
                job=job,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
                stack=stack,
                env=env,
                jumps=jumps,
            )

            if kind == "next":
                if value is None or value == NEXT_JOB:
                    logger.info("  > 步骤 {} 的 next: 结束工作流 {}", step.name, job.name)
                    return NEXT_JOB
                logger.info("  > 步骤 {} 的 next: 切换到工作流 {}", step.name, value)
                return value
            if kind == "jump":
                logger.info("  > 步骤 {} 跳转到 {}", step.name, value)
                cursor = index_of[value]
                single = False
                explicit = True
                continue
            if kind == "invoke":
                spec: StepInvoke = value
                invoke_params = self._resolve_params(
                    spec.params,
                    data=data,
                    params=params,
                    globals_=globals_,
                    recipe=recipe,
                    step=step,
                )
                logger.info(
                    "  > 步骤 {} invoke {} params={}",
                    step.name,
                    spec.step,
                    json.dumps(invoke_params, ensure_ascii=False, default=str),
                )
                result = self._run_frames(
                    steps,
                    index_of,
                    jumps,
                    redirects,
                    index_of[spec.step],
                    single=True,
                    params=invoke_params,
                    recipe=recipe,
                    job=job,
                    data=data,
                    globals_=globals_,
                    cwd=cwd,
                    stack=stack,
                    env=env,
                    depth=depth + 1,
                )
                if result is not None:
                    return result
                if single:
                    return None
                cursor += 1
                continue
            # kind == "fall"
            if single:
                return None
            cursor += 1
        return None

    def _execute_step(
        self,
        step: Step,
        *,
        linked: list[Step],
        recipe: Recipe,
        job: Job,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        env: dict[str, str] | None,
        jumps: dict[str, str],
    ) -> tuple[str, Any]:
        """执行步骤主体，返回去向 ``(kind, value)``，并处理 errskip。"""
        try:
            self._run_step(
                step,
                linked=linked,
                recipe=recipe,
                job=job,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
                stack=stack,
                env=env,
            )
            return self._success_flow(
                step,
                recipe=recipe,
                job=job,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
                jumps=jumps,
            )
        except InteractiveInputError:
            raise
        except StepError as exc:
            if step.errskip == STEP_ERR_CRASH:
                logger.error("步骤 {} 失败 (errskip:crash): {}", step.name, exc)
                raise
            if step.errskip == STEP_ERR_STOP:
                logger.error("步骤 {} 失败 (errskip:stop): 终止作业 {}", step.name, job.name)
                raise JobStop(job.name, step.name, exc) from exc
            self.failed = True
            if step.trigger.error is not None:
                logger.error(
                    "步骤 {} 失败 (errskip:{}): 按 trigger.error 处理",
                    step.name,
                    step.errskip,
                )
                return self._action_flow(step.trigger.error)
            target = step.jump or jumps.get(step.name)
            if target is not None:
                logger.error(
                    "步骤 {} 失败 (errskip:{}): 跳转到 {}", step.name, step.errskip, target
                )
                return ("jump", target)
            logger.error(
                "步骤 {} 失败 (errskip:{}): 继续下一个步骤", step.name, step.errskip
            )
            return ("fall", None)

    def _success_flow(
        self,
        step: Step,
        *,
        recipe: Recipe,
        job: Job,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
        jumps: dict[str, str],
    ) -> tuple[str, Any]:
        """步骤成功后按优先级计算去向。"""
        if step.next is not None:
            return ("next", step.next)
        if step.switch is not None:
            action = self._match_switch(
                step.switch,
                step=step,
                recipe=recipe,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
            )
            if action is not None:
                return self._action_flow(action)
        if step.trigger.success is not None:
            return self._action_flow(step.trigger.success)
        if step.invoke is not None:
            return ("invoke", step.invoke)
        target = step.jump or jumps.get(step.name)
        if target is not None:
            return ("jump", target)
        return ("fall", None)

    @staticmethod
    def _action_flow(action: StepAction) -> tuple[str, Any]:
        if action.invoke is not None:
            return ("invoke", action.invoke)
        assert action.jump is not None
        return ("jump", action.jump)

    def _match_switch(
        self,
        switch: StepSwitch,
        *,
        step: Step,
        recipe: Recipe,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
    ) -> StepAction | None:
        selector = switch.selector
        if is_value_ref(selector):
            value = self._resolve_ref(
                selector,
                data=data,
                params=params,
                globals_=globals_,
                recipe=recipe,
                step=step,
            )
        elif isinstance(selector, str):
            value = self._eval_selector(
                selector,
                step=step,
                recipe=recipe,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
            )
        else:
            value = selector
        key = str(value)
        for case_key, action in switch.cases:
            if case_key == key:
                logger.info("  > 步骤 {} switch 命中 {!r}", step.name, key)
                return action
        logger.debug("  - 步骤 {} switch 未命中 {!r}", step.name, key)
        return None

    def _eval_selector(
        self,
        selector: str,
        *,
        step: Step,
        recipe: Recipe,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
    ) -> Any:
        """按 Python 表达式求值 switch.selector；未知裸名字按字面字符串处理。"""
        ns = _LiteralNamespace(self._get_expr_ns(recipe))
        ns["data"] = list(data)
        ns["params"] = dict(params)
        ns["globals"] = dict(globals_)
        # selector 里的相对路径按步骤工作区解析，和 exec/eval 保持一致。
        with _PYTHON_CWD_LOCK:
            previous = os.getcwd()
            os.chdir(cwd)
            try:
                return builtins.eval(selector, ns, ns)
            except SyntaxError:
                # 不是合法 Python 表达式时按字面字符串处理（例如 "hello world"）。
                return selector
            except (Exception, SystemExit):
                logger.error(
                    "步骤 {} 的 switch.selector 求值失败:\n{}",
                    step.name,
                    traceback.format_exc(),
                )
                raise ExpressionError(
                    f"{recipe.path.name} 步骤 {step.name} switch.selector 求值失败: "
                    f"{selector!r}"
                ) from None
            finally:
                os.chdir(previous)

    def _flow_tables(
        self,
        steps: list[Step],
        index_of: dict[str, int],
        job_names: set[str],
        *,
        where: str,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """校验并汇总步骤的控制字段，返回 (跳转表, 重定向表)。"""

        def check_step(name: str, field: str) -> None:
            if name not in index_of:
                raise RecipeError(f"{where}: {field} 引用了不存在的步骤 {name!r}")

        def check_action(action: StepAction, field: str) -> None:
            if action.jump is not None:
                check_step(action.jump, f"{field}.jump")
            if action.invoke is not None:
                check_step(action.invoke.step, f"{field}.invoke")

        jumps: dict[str, str] = {}
        redirects: dict[str, str] = {}

        def add_jump(src: str, dst: str) -> None:
            if src in redirects:
                raise RecipeError(
                    f"{where}: {src!r} 同时出现在 jump/back 和 redirect/reback 里，跳转冲突"
                )
            if src in jumps and jumps[src] != dst:
                raise RecipeError(
                    f"{where}: {src!r} 有多个跳转目标 ({jumps[src]!r} / {dst!r})"
                )
            jumps[src] = dst

        def add_redirect(src: str, dst: str) -> None:
            if src in jumps:
                raise RecipeError(
                    f"{where}: {src!r} 同时出现在 jump/back 和 redirect/reback 里，跳转冲突"
                )
            if src in redirects and redirects[src] != dst:
                raise RecipeError(
                    f"{where}: {src!r} 有多个重定向目标 ({redirects[src]!r} / {dst!r})"
                )
            redirects[src] = dst

        for step in steps:
            if step.jump is not None:
                check_step(step.jump, f"步骤 {step.name} 的 jump")
            if step.next is not None and step.next != NEXT_JOB and step.next not in job_names:
                raise RecipeError(
                    f"{where}: 步骤 {step.name} 的 next 引用了不存在的作业 {step.next!r}"
                )
            for name in step.linkup:
                check_step(name, f"步骤 {step.name} 的 linkup")
            for action_name in ("success", "error"):
                action = getattr(step.trigger, action_name)
                if action is not None:
                    check_action(action, f"步骤 {step.name} 的 trigger.{action_name}")
            if step.switch is not None:
                for key, action in step.switch.cases:
                    check_action(action, f"步骤 {step.name} 的 switch.case[{key!r}]")
            if step.invoke is not None:
                check_step(step.invoke.step, f"步骤 {step.name} 的 invoke")
            for src, dst in step.forward.jump:
                check_step(src, f"步骤 {step.name} 的 forward.jump 键")
                check_step(dst, f"步骤 {step.name} 的 forward.jump 值")
                add_jump(src, dst)
            for src, dst in step.forward.redirect:
                check_step(src, f"步骤 {step.name} 的 forward.redirect 键")
                check_step(dst, f"步骤 {step.name} 的 forward.redirect 值")
                add_redirect(src, dst)
            for src in step.forward.back:
                check_step(src, f"步骤 {step.name} 的 forward.back")
                add_jump(src, step.name)
            for src in step.forward.reback:
                check_step(src, f"步骤 {step.name} 的 forward.reback")
                add_redirect(src, step.name)
        return jumps, redirects

    # ----------------------------------------------------------------- step

    def _run_step(
        self,
        step: Step,
        *,
        linked: list[Step],
        recipe: Recipe,
        job: Job,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        env: dict[str, str] | None = None,
    ) -> None:
        """执行一个步骤；有 linkup 时和联动的步骤并发执行。"""
        if not linked:
            self._run_step_own(
                step,
                recipe=recipe,
                job=job,
                data=data,
                params=params,
                globals_=globals_,
                cwd=cwd,
                stack=stack,
                env=env,
            )
            return

        members = [step, *linked]
        names = ", ".join(member.name for member in members)
        logger.info("  || 联动运行: {}", names)

        failures: list[tuple[Step, BaseException]] = []
        with guard.guarded() as stdin_guard:
            with ThreadPoolExecutor(max_workers=len(members)) as pool:
                futures = {
                    pool.submit(
                        self._run_step_own,
                        member,
                        recipe=recipe,
                        job=job,
                        data=data,
                        params=params,
                        globals_=globals_,
                        cwd=cwd,
                        stack=stack,
                        env=env,
                    ): member
                    for member in members
                }
                for future in as_completed(futures):
                    try:
                        future.result()
                    except BaseException as exc:  # noqa: BLE001
                        failures.append((futures[future], exc))
                        # proceed 时联动的步骤继续跑完，其余等级都整组终止
                        if step.errskip != STEP_ERR_PROCEED:
                            stdin_guard.kill_all()

        if stdin_guard.hit is not None:
            raise InteractiveInputError(
                f"{recipe.path.name} 联动组 {names}: 期间 {stdin_guard.hit} 读了 stdin，"
                "说明它是交互式程序；已终止整个联动组。请把它单独串行执行（不要和别的步骤联动）。"
            )
        if failures:
            # 表达式错误优先级最高：即使联动的其他成员只是普通失败，也必须整组中止。
            for _member, exc in failures:
                if isinstance(exc, ExpressionError):
                    raise exc
            for member, exc in failures:  # 失败策略用发起联动的那个步骤的
                if member is step:
                    raise exc
            raise failures[0][1]

    def _run_step_own(
        self,
        step: Step,
        *,
        recipe: Recipe,
        job: Job,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        cwd: Path,
        stack: tuple[Path, ...],
        env: dict[str, str] | None = None,
    ) -> None:
        logger.info("  * 步骤: {}", step.name)

        step_env = self._resolve_env(recipe, job, step, inherited=env)
        if step_env:
            logger.info("    环境: {}", "; ".join(f"{k}={v}" for k, v in step_env.items()))

        effective_expr = self._effective_expr(recipe, job, step)
        eval_run = should_eval_expression(effective_expr, "run")
        eval_call = should_eval_expression(effective_expr, "call")
        ns = self._get_expr_ns(recipe) if (eval_run or eval_call) else None

        for command in step.run:
            parts = [
                self._subst(token, data, params, globals_, recipe, step)
                for token in command
            ]
            if eval_run:
                parts = [substitute_in_value(p, ns, True) for p in parts]
            if not parts or not str(parts[0]):
                raise RecipeError(f"{recipe.path.name} 步骤 {step.name}: 指令不能为空")
            line = " ".join(str(part) for part in parts)
            self._exec_shell(line, cwd=cwd, recipe=recipe, step=step, env=step_env)

        for rel_path, raw_params in step.call:
            call_params = dict(globals_)
            call_params.update(
                self._resolve_params(
                    raw_params,
                    data=data,
                    params=params,
                    globals_=globals_,
                    recipe=recipe,
                    step=step,
                )
            )
            if eval_call:
                rel_path = str(substitute_in_value(rel_path, ns, True))
                call_params = {
                    key: substitute_in_value(value, ns, True)
                    for key, value in call_params.items()
                }
            target = (recipe.dir / rel_path).resolve()
            if target.is_dir():
                for name in RECIPE_NAMES:
                    candidate = target / name
                    if candidate.is_file():
                        target = candidate
                        break
                else:
                    raise RecipeError(
                        f"{recipe.path.name} 步骤 {step.name}: 目录 {target} 中没有配方文件"
                    )
            logger.info(
                "  * 调用 {} params={}",
                target,
                json.dumps(call_params, ensure_ascii=False, default=str),
            )
            self._run_recipe(
                target,
                globals_=call_params,
                stack=stack + (recipe.path,),
                top=False,
                env=step_env,
            )

        self._run_step_python(step, recipe=recipe, cwd=cwd)

    # ----------------------------------------------------------------- 工具

    def _resolve_ref(
        self,
        ref: dict[str, Any],
        *,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        recipe: Recipe,
        step: Step,
    ) -> Any:
        """解析 ``{"data": n}`` / ``{"params": name}`` / ``{"global": name}``。"""
        key, name = next(iter(ref.items()))
        if key == "data":
            return self._subst(name, data, params, globals_, recipe, step)
        source = params if key == "params" else globals_
        if name not in source:
            raise RecipeError(
                f"{recipe.path.name} 步骤 {step.name}: {key} 中不存在参数 {name!r}"
            )
        return source[name]

    def _resolve_params(
        self,
        raw: tuple[tuple[str, Any], ...],
        *,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        recipe: Recipe,
        step: Step,
    ) -> dict[str, Any]:
        """把参数表里的引用对象解析成实际值。"""
        result: dict[str, Any] = {}
        for name, value in raw:
            if is_value_ref(value):
                value = self._resolve_ref(
                    value,
                    data=data,
                    params=params,
                    globals_=globals_,
                    recipe=recipe,
                    step=step,
                )
            result[name] = value
        return result

    def _subst(
        self,
        token: Any,
        data: list[Any],
        params: dict[str, Any],
        globals_: dict[str, Any],
        recipe: Recipe,
        step: Step,
    ) -> Any:
        """把 run 中的数字下标 / data / params / global 引用替换成实际值。"""
        if is_value_ref(token):
            return self._resolve_ref(
                token,
                data=data,
                params=params,
                globals_=globals_,
                recipe=recipe,
                step=step,
            )
        if isinstance(token, bool) or not isinstance(token, int):
            return token
        if not 0 <= token < len(data):
            raise RecipeError(
                f"{recipe.path.name} 步骤 {step.name}: data 下标 {token} 越界"
                f" (data 共 {len(data)} 项)"
            )
        value = data[token]
        if value is None:
            raise RecipeError(
                f"{recipe.path.name} 步骤 {step.name}: data[{token}] 为 null，不能作为参数"
            )
        return value

    def _exec(self, argv: list[Any], *, cwd: Path, recipe: Recipe, step: Step) -> None:
        if not argv or not str(argv[0]):
            raise RecipeError(f"{recipe.path.name} 步骤 {step.name}: 指令不能为空")

        pretty = " ".join(str(a) for a in argv)
        logger.info("    $ {}   (cwd: {}, shell)", pretty, cwd)
        if self.dry_run:
            return

        returncode = self._spawn(pretty, cwd=cwd, recipe=recipe, step=step, pretty=pretty)
        if returncode != 0:
            raise StepError(
                f"{recipe.path.name} 步骤 {step.name}: 指令失败 (退出码 {returncode}): {pretty}",
                returncode=returncode,
            )

    def _exec_shell(
        self,
        line: str,
        *,
        cwd: Path,
        recipe: Recipe,
        step: Step,
        env: dict[str, str] | None = None,
        announce: bool = True,
    ) -> None:
        """执行一条 shell 命令行（由命令片段拼成，或来自无法解析成程序的命令）。"""
        if announce:
            logger.info("    $ {}   (cwd: {}, shell)", line, cwd)
        if self.dry_run:
            return

        returncode = self._spawn(line, cwd=cwd, recipe=recipe, step=step, pretty=line, env=env)
        if returncode != 0:
            raise StepError(
                f"{recipe.path.name} 步骤 {step.name}: 指令失败 (退出码 {returncode}): {line}",
                returncode=returncode,
            )

    def _spawn(
        self,
        command: str | list[str],
        *,
        cwd: Path,
        recipe: Recipe,
        step: Step,
        pretty: str,
        env: dict[str, str] | None = None,
    ) -> int:
        """启动指令并等它结束，返回退出码。

        ``command`` 是字符串时交给系统 shell 执行，是列表时直接启动。
        ``env`` 是配方声明的环境变量增量，会叠加在进程自身环境之上。
        并发运行（联动）期间用 ``guard`` 的哨兵 stdin（并让子进程脱离控制台输入），
        这样交互式程序不会卡住整个构建，而是被守卫发现后整组杀掉。
        """
        shell = isinstance(command, str)
        display = command if shell else command[0]
        full_env = {**os.environ, **env} if env else None
        stdin_guard = guard.current()
        if stdin_guard is None:
            try:
                return subprocess.run(
                    command, cwd=str(cwd), shell=shell, env=full_env
                ).returncode
            except OSError as exc:
                raise StepError(
                    f"{recipe.path.name} 步骤 {step.name}: 无法执行 {display}: {exc}"
                ) from exc

        stream = stdin_guard.new_stdin()
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=stream,
                shell=shell,
                creationflags=_NO_WINDOW,
                env=full_env,
            )
        except OSError as exc:
            stream.close()
            raise StepError(
                f"{recipe.path.name} 步骤 {step.name}: 无法执行 {display}: {exc}"
            ) from exc
        stdin_guard.track(proc, stream, pretty)
        return proc.wait()

    @staticmethod
    def _is_program(token: str, cwd: Path) -> bool:  # pragma: no cover
        # 统一走 shell：此方法已不再使用
        return False

    @staticmethod
    def _resolve_program(program: str, cwd: Path) -> str:
        """优先把相对路径解析成工作目录下的绝对路径，找不到就交给 PATH。"""
        candidate = Path(program)
        if candidate.is_absolute():
            return program
        local = cwd / candidate
        if local.exists():
            return str(local)
        return program
