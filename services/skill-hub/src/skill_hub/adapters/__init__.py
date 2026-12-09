"""
模块定位：Skill Hub adapters 层包导出。
核心职责：汇总持久化仓储、MinIO 对象存储与 FastAPI 入站路由适配器。
设计边界：严格实现 `application/ports/` 定义的契约，不把外部框架细节反向暴露到内层。
协作关系：由 `bootstrap/composition.py` 组装。
"""
