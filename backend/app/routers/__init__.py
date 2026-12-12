"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

固定前缀的业务路由（管道、换用）必须先注册：资源路由里的 /api/{module}
是动态路径，先注册会把 /api/pipeline/task-status 之类当成模块名。
"""
from __future__ import annotations

from app.routers import replacement, pipeline, resource

ROUTERS = [pipeline, replacement, resource]
