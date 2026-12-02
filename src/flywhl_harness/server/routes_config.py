"""配置界面的接口：读取、试算、保存并热更新用户配置，管理控制台保存的密钥，测试模型连通性。

能改到什么程度由 ``policy`` 决定（命令行按暴露面算出，见 ``exposure.config_policy``）：

- ``full``：回环地址加访问令牌（默认）。全部能改，放宽的设置要确认；
- ``safe``：``--expose`` 而没有开终端。放宽的设置不能改：hook、MCP、关沙箱等于在宿主机上执行任意命令，
  与终端同一级权限，终端没开就不该从这里开出来；
- ``readonly``：``--no-token``。同一台机器上的任何程序都能连上来，只能看。

放宽确认与项目配置信任同一个思路：服务端算出放宽项，客户端回传这份清单的摘要，服务端重算后必须一致。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import config_edit as ce
from .. import keystore
from ..runtime.projects import HarnessPool

POLICY_TEXT = {
    "full": "",
    "safe": "控制台对外监听且没有开集成终端：放宽权限、沙箱、联网和会执行命令的设置（hook、MCP、验收命令）不能在这里改",
    "readonly": "控制台没有访问令牌（--no-token）：配置只能查看",
}


class ValuesBody(BaseModel):
    values: dict[str, Any]
    project: str | None = None


class SaveBody(BaseModel):
    values: dict[str, Any]
    base: str
    confirm: str | None = None


class SecretBody(BaseModel):
    value: str


class TestBody(BaseModel):
    values: dict[str, Any] | None = None   # 不给时用磁盘上现在的用户配置
    confirm: str | None = None
    model: str | None = None               # 不给时测主模型
    project: str | None = None


def config_router(pool: HarnessPool, *, policy: str = "full") -> APIRouter:
    if policy not in ce.POLICIES:
        raise ValueError(f"未知的配置编辑策略：{policy}")
    r = APIRouter()
    testing = asyncio.Lock()

    def writable() -> None:
        if policy == "readonly":
            raise HTTPException(403, POLICY_TEXT["readonly"])

    def pid_of(project: str | None) -> str:
        pid = project or pool.default_id
        if pool.project(pid) is None:
            raise HTTPException(404, f"项目不存在：{pid}")
        return pid

    def current_user() -> tuple[dict[str, Any], str, str | None]:
        user, base, err = ce.read_user()
        return ce.flatten(user), base, err

    def old_config(flat: dict[str, Any]) -> Any:
        try:
            return ce.user_config(ce.unflatten(flat))
        except (ValueError, TypeError):   # 现在的文件本身就写坏了：按默认值比较，放宽项只多不少
            return ce.user_config({})

    def evaluate(values: dict[str, Any]) -> dict[str, Any]:
        """校验 + 在每个已打开的项目上试加载 + 放宽判定。不写文件。"""
        old, base, err = current_user()
        hidden = ce.secret_values(old) | ce.secret_values(values)
        try:
            new = ce.unmask(values, old)
        except ValueError as e:
            return {"errors": {"_": ce.scrub(str(e), hidden)}, "values": None, "base": base}
        hidden |= ce.secret_values(new)
        errors = ce.validate(new)
        if not errors:
            nested = ce.unflatten(new)
            for pid, _ in pool.harnesses():
                if pid == pool.default_id and pool.default_loader is None:
                    continue   # 没有加载函数：默认项目改了配置要重启，试加载不了
                try:
                    pool.load_for(pid, user_data=nested)
                except Exception as e:   # noqa: BLE001 —— 与项目配置、命令行参数冲突
                    name = (pool.project(pid).name if pool.project(pid) else pid)
                    errors[f"@{pid}"] = f"项目 {name} 按新配置加载失败：{e}"
        risky = ce.loosened(old_config(old), ce.user_config(ce.unflatten(new))) if not errors else []
        # 放宽项会引用 hook 命令、MCP 启动参数，错误信息会带上写错的值：返回之前把密钥换掉（摘要按换过的算）
        risky = [ce.scrub(line, hidden) for line in risky]
        errors = {k: ce.scrub(v, hidden) for k, v in errors.items()}
        changed = sorted(k for k in {*old, *new} if old.get(k) != new.get(k))
        return {"errors": errors, "values": new, "base": base, "file_error": err, "risky": risky,
                "digest": ce.digest_of(risky), "changed": changed, "warnings": warnings(new, changed)}

    def warnings(new: dict[str, Any], changed: list[str]) -> list[dict[str, str]]:
        out = []
        if new.get("api_key"):
            out.append({"key": "api_key", "text": "密钥写在了配置文件里：Agent 执行的命令可能读到它，建议改用“密钥”一栏保存"})
        trace: dict[str, Any] = {}
        try:
            pool.load_for(pool.default_id, trace=trace)
        except Exception:   # noqa: BLE001 —— 只是为了标出被覆盖的项，加载不了就不标
            return out
        src = ce.sources(trace)
        for k in changed:
            top = src.get(k, ["default"])[-1]
            if top in ("project", "env", "cli"):
                out.append({"key": k, "text": f"默认项目里这一项来自{ce.SOURCE_LABELS[top]}，保存后不生效"})
        return out

    # ------------------------------------------------------------------ 读取
    @r.get("/config")
    async def get_config(project: str | None = None) -> dict[str, Any]:
        pid = pid_of(project)
        p = pool.project(pid)
        user, base, err = current_user()
        trace: dict[str, Any] = {}
        h = pool.opened(pid)
        load_error = None
        try:
            cfg, pending = pool.load_for(pid, trace=trace)
        except Exception as e:   # noqa: BLE001 —— 页面照样能打开，把错误显示出来
            cfg, pending, load_error = (h.config if h is not None else None), None, ce.scrub(str(e), ce.secret_values(user))
        effective = ce.config_values(cfg) if cfg is not None else {}
        running = ce.config_values(h.config) if h is not None else effective
        return {
            "policy": policy, "policy_reason": POLICY_TEXT[policy],
            "path": str(ce.user_file()), "exists": base != ce.MISSING, "base": base, "file_error": err,
            "groups": [{"id": g, "label": label} for g, label in ce.GROUPS],
            "schema": [f.to_dict() for f in ce.schema()],
            "user": ce.mask(user),
            "project": {
                "id": pid, "name": p.name if p else pid, "root": p.root if p else "", "open": h is not None,
                "default": pid == pool.default_id, "effective": ce.mask(effective),
                "sources": ce.sources(trace) if load_error is None else {},
                "env": trace.get("env") or {}, "config_path": trace.get("project_path"), "load_error": load_error,
                "trust_pending": pending is not None,
                # 生效的（正在用的 Harness）与磁盘上的不一致：等运行结束，或者重建失败了
                "unapplied": sorted(k for k in effective if running.get(k) != effective.get(k)),
            },
            "status": pool.apply_states(),
            "hot": pool.default_loader is not None,
        }

    @r.get("/config/providers")
    async def providers() -> dict[str, Any]:
        """供应商档案、模型表与密钥状态。密钥只给“有没有、在哪”，不给值。"""
        from ..llm.models import MODELS
        from ..llm.profiles import AUTO_ORDER, PROFILES

        names = {n for p in PROFILES.values() for n in p.key_env} | set(keystore.saved_names())
        user, _, _ = current_user()
        names |= {v for k, v in user.items() if k == "api_key_env" and isinstance(v, str)}
        for spec in (user.get("web.backend") or {}).values():
            if isinstance(spec, dict) and isinstance(spec.get("api_key_env"), str):
                names.add(spec["api_key_env"])
        names = {n for n in names if keystore.NAME.fullmatch(n)}
        secrets = {n: keystore.status(n) for n in sorted(names)}

        def key_state(p: Any) -> str | None:
            if not p.needs_key:
                return "none"
            return next((secrets.get(n) for n in p.key_env if secrets.get(n)), None)

        return {
            "auto_order": list(AUTO_ORDER),
            "profiles": [{"name": p.name, "label": p.label, "kind": p.kind, "default_model": p.default_model,
                          "base_url": p.resolved_base_url(), "base_url_env": p.base_url_env, "key_env": list(p.key_env),
                          "needs_key": p.needs_key, "key": key_state(p)} for p in PROFILES.values()],
            "models": [{"name": m.id, "provider": m.provider, "context_window": m.context_window,
                        "max_output": m.max_output, "input_price": m.input_price, "output_price": m.output_price,
                        "currency": m.currency, "supports_tools": m.supports_tools,
                        "supports_thinking": m.supports_thinking} for m in MODELS.values()],
            "secrets": secrets,
            "secrets_path": str(keystore.secrets_path()),
        }

    # ------------------------------------------------------------------ 试算与保存
    @r.post("/config/preview")
    async def preview(body: ValuesBody) -> dict[str, Any]:
        out = evaluate(body.values)
        out.pop("values", None)
        return {**out, "blocked": bool(out.get("risky")) and policy == "safe"}

    @r.put("/config")
    async def save(body: SaveBody) -> dict[str, Any]:
        writable()
        out = evaluate(body.values)
        if out["errors"]:
            raise HTTPException(422, {"code": "invalid", "errors": out["errors"]})
        risky = out["risky"]
        if risky and policy == "safe":
            raise HTTPException(403, {"code": "blocked", "message": POLICY_TEXT["safe"], "risky": risky})
        if risky and body.confirm != out["digest"]:
            raise HTTPException(409, {"code": "confirm", "message": "这些改动会放宽限制，请逐条确认", "risky": risky,
                                      "digest": out["digest"]})
        try:
            base = ce.write_user(ce.unflatten(out["values"]), body.base)
        except ce.ConfigConflict as e:
            raise HTTPException(409, {"code": "conflict", "message": str(e)}) from None
        except ValueError as e:   # 序列化不了（null 值等）
            raise HTTPException(422, {"code": "invalid", "errors": {"_": ce.scrub(str(e), ce.secret_values(out["values"]))}}) from None
        pool.note_saved()
        status = await pool.apply_all()
        return {"ok": True, "base": base, "changed": out["changed"], "status": status}

    # ------------------------------------------------------------------ 密钥
    @r.put("/config/secrets/{name}")
    async def put_secret(name: str, body: SecretBody) -> dict[str, Any]:
        writable()
        try:
            keystore.put(name, body.value)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        pool.note_saved()
        status = await pool.apply_all()
        return {"name": name, "status": keystore.status(name), "apply": status}

    @r.delete("/config/secrets/{name}")
    async def delete_secret(name: str) -> dict[str, Any]:
        writable()
        try:
            removed = keystore.delete(name)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        pool.note_saved()
        status = await pool.apply_all() if removed else pool.apply_states()
        return {"name": name, "removed": removed, "status": keystore.status(name), "apply": status}

    # ------------------------------------------------------------------ 连通性
    @r.post("/config/test-model")
    async def test_model(body: TestBody) -> dict[str, Any]:
        """用候选配置跑两项检查（流式文本、工具往返），会产生两三次很小的真实调用。
        候选配置改了请求去向（供应商、地址、密钥变量）时同样要确认：否则“测试”就能把密钥发到任意地址。"""
        from ..llm.doctor import check_model

        writable()
        pid = pid_of(body.project)
        user_data = None
        if body.values is not None:
            out = evaluate(body.values)
            if out["errors"]:
                raise HTTPException(422, {"code": "invalid", "errors": out["errors"]})
            if out["risky"] and policy == "safe":
                raise HTTPException(403, {"code": "blocked", "message": POLICY_TEXT["safe"], "risky": out["risky"]})
            if out["risky"] and body.confirm != out["digest"]:
                raise HTTPException(409, {"code": "confirm", "message": "测试会按这些放宽的设置发出请求，请先确认",
                                          "risky": out["risky"], "digest": out["digest"]})
            user_data = ce.unflatten(out["values"])
        try:
            cfg, _ = pool.load_for(pid, user_data=user_data)
        except Exception as e:   # noqa: BLE001
            hidden = ce.secret_values(ce.flatten(user_data)) if user_data else ce.secret_values(current_user()[0])
            raise HTTPException(409, f"配置加载失败：{ce.scrub(str(e), hidden)}") from None
        if testing.locked():
            raise HTTPException(429, "上一次测试还没结束")
        async with testing:
            res = await check_model(cfg, body.model or cfg.model or "", timeout=90)
        return {"ok": res.ok, "spec": res.spec, "label": res.label, "served_model": res.served_model,
                "steps": [{"name": s.name, "ok": s.ok, "detail": s.detail, "seconds": round(s.seconds, 2)} for s in res.steps],
                "error": res.error, "usage": {"input": res.input_tokens, "output": res.output_tokens,
                                              "cache_read": res.cache_read_tokens, "cost_usd": res.cost_usd}}

    @r.post("/config/apply")
    async def apply_now(project: str | None = None) -> dict[str, Any]:
        """按磁盘上现在的配置重建（项目配置改过之后用；用户配置的修改会自动应用）。"""
        writable()
        if project is not None:
            await pool.apply(pid_of(project))
            return {"status": pool.apply_states()}
        return {"status": await pool.apply_all()}

    return r


__all__ = ["POLICY_TEXT", "config_router"]
