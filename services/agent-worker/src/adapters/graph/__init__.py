"""
模块定位：adapters.graph 包入口。
核心职责：承载 LangGraph 执行图与应用步骤契约之间的胶水代码。
设计边界：图节点不直接提交终态，终态仍由 application 用例和业务仓储门禁处理。
"""
