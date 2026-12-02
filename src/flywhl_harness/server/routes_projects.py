"""项目管理接口：清单、添加 / 改名 / 置顶 / 移除、工作区信任与项目配置信任、“添加项目”的目录补全。

- 这些接口只动清单（``~/.flywhl/projects.json``）和信任记录（``trusted.json``），不碰项目里的文件；
- 访问控制与其余接口相同（Host 白名单、同源写、令牌、请求体上限都在应用的中间件里）；
- 项目配置的信任要带上 digest：它对应页面上展示给人看的那份内容，文件在确认前变了就拒绝，免得批准了没看过的设置；
- 默认项目（``-w`` 指定的目录）的配置在启动时加载：确认后写入信任记录，重启 ``flywhl serve`` 才生效。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import record_trust, record_workspace_trust
from ..runtime.manager import Harness
from ..runtime.projects import HarnessPool, Project, ProjectBusy, ProjectError, ProjectExists, list_dirs, project_id


class AddProject(BaseModel):
    path: str
    name: str | None = None


class ProjectPatch(BaseModel):
    name: str | None = None
    pinned: bool | None = None


class TrustBody(BaseModel):
    confirm: bool = False


class TrustConfigBody(BaseModel):
    digest: str


def projects_info(pool: HarnessPool, h: Harness) -> dict[str, Any]:
    """``/api/info`` 的 ``projects`` 字段：默认项目、这次请求所在的项目、所有已打开项目待处理审批的总数（侧边栏角标）。"""
    return {"default": pool.default_id, "current": project_id(h.workspace_root), "max_open": pool.max_open,
            "open": len(pool.harnesses()),
            "pending_approvals": sum(len(x.store.list_approvals("pending")) for _, x in pool.harnesses())}


def projects_router(pool: HarnessPool) -> APIRouter:
    r = APIRouter()

    def project_or_404(pid: str) -> Project:
        p = pool.project(pid)
        if p is None:
            raise HTTPException(404, f"项目不存在：{pid}")
        return p

    @r.get("/projects")
    async def list_projects() -> list[dict[str, Any]]:
        return [pool.describe(p) for p in pool.projects()]

    @r.post("/projects", status_code=201)
    async def add_project(body: AddProject) -> dict[str, Any]:
        """只登记，不打开：第一次访问 ``/api/p/{pid}/…`` 时才建 Harness。"""
        try:
            p = pool.add(body.path, body.name)
        except ProjectExists as e:
            raise HTTPException(409, str(e)) from None
        except ProjectError as e:
            raise HTTPException(400, str(e)) from None
        return pool.describe(p)

    @r.patch("/projects/{pid}")
    async def patch_project(pid: str, body: ProjectPatch) -> dict[str, Any]:
        project_or_404(pid)
        try:
            p = pool.registry.update(pid, name=body.name, pinned=body.pinned)
        except KeyError:
            raise HTTPException(409, "这个项目不在清单里（家目录这类不能登记的默认项目），不能改名或置顶") from None
        except ProjectError as e:
            raise HTTPException(400, str(e)) from None
        return pool.describe(p)

    @r.delete("/projects/{pid}")
    async def delete_project(pid: str) -> dict[str, Any]:
        """只从清单移除，不碰文件（项目自己的 .flywhl/ 也留着，再次添加时会话都还在）。"""
        project_or_404(pid)
        try:
            removed = await pool.remove(pid)
        except (ProjectBusy, ProjectError) as e:
            raise HTTPException(409, str(e)) from None
        return {"ok": removed}

    @r.post("/projects/{pid}/trust")
    async def trust_project(pid: str, body: TrustBody) -> dict[str, Any]:
        """信任工作区：之后新建的会话不再因为读了项目文件而开局带污点。已有的会话不变。"""
        p = project_or_404(pid)
        if not body.confirm:
            raise HTTPException(400, "需要 confirm: true：确认这些文件是你自己或你信得过的人写的")
        record_workspace_trust(p.root)
        pool.emit(pid, "trust")
        return pool.describe(p)

    @r.post("/projects/{pid}/trust-config")
    async def trust_config(pid: str, body: TrustConfigBody) -> dict[str, Any]:
        """信任项目配置里需要信任才生效的设置（hook、MCP、放宽的权限……），然后重建这个项目的 Harness。"""
        p = project_or_404(pid)
        if pid == pool.default_id:
            req = pool.default_config_trust
            if req is None:
                raise HTTPException(409, "默认项目没有等待信任的配置")
            if body.digest != req.digest:
                raise HTTPException(409, "digest 与启动时加载的配置不一致：请刷新后重新查看")
            record_trust(req)
            if pool.default_loader is None:   # 没有加载参数：重建不了，重启后生效
                pool.default_config_trust = None
                pool.emit(pid, "trust-config")
                return {**pool.describe(p), "restart_required": True}
            st = await pool.apply(pid)   # 有运行时记成待应用，结束后自动重建
            pool.emit(pid, "trust-config")
            if st.state == "failed":
                raise HTTPException(409, f"已记下信任，但按新配置重建失败：{st.error}")
            return {**pool.describe(p), "restart_required": False, "apply": st.to_dict()}
        h = pool.opened(pid)
        if h is not None and pool.busy(h):
            raise HTTPException(409, "项目里有正在运行的任务，结束后再确认")
        try:
            _, req = pool.load_config(Path(p.root))
        except ValueError as e:
            raise HTTPException(409, str(e)) from None
        if req is None:
            raise HTTPException(409, "这个项目没有等待信任的配置（可能已经信任过，或文件已删除）")
        if body.digest != req.digest:
            raise HTTPException(409, "配置文件在你查看之后变了：请刷新后重新查看要信任的内容")
        record_trust(req)
        pool.refresh_guards()   # 信任过的配置可能改了 data_dir：外层项目的只读清单跟着更新（没打开的项目也一样）
        if h is not None:
            try:
                await pool.reload(pid)
            except ProjectBusy as e:
                raise HTTPException(409, str(e)) from None
            except ValueError as e:
                raise HTTPException(409, f"已记下信任，但重新打开项目失败：{e}") from None
        pool.emit(pid, "trust-config")
        return {**pool.describe(p), "restart_required": False}

    @r.get("/dirs")
    async def dirs(path: str | None = None, hidden: bool = False) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(list_dirs, path, hidden=hidden)
        except ProjectError as e:
            raise HTTPException(400, str(e)) from None

    return r


__all__ = ["projects_info", "projects_router"]
