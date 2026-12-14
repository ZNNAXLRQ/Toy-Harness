# 移植说明：内置工具、参数 Schema、注册及审批适配分别拆分，详见各模块头部。
# 文件写入的补偿凭据与回滚入口从 file_write 导出，供后端接线任务调用。

from app.tools.file_write import FileWrite, FileWriteResult

__all__ = ["FileWrite", "FileWriteResult"]
