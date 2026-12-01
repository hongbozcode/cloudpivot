from typing import Any

from deepagents import create_deep_agent
from langchain.agents.middleware import AgentMiddleware, TodoListMiddleware
from langchain_core.language_models import BaseChatModel
from langgraph.types import Checkpointer

from connection.llm import get_llm
from connection.models import PersonalModel

from content.middleware.model_budget import ModelBudget
from content.middleware.wait_rate_limit import wait_rate_limit
from content.skills_package import PERSONAL_SKILLS_PATH
from content.tools.document_visual_tools import export_document_screenshot, inspect_document_layout_tool
from content.tools.skill_tools import copy_skill_asset
from content.tools import document_execution, document_tools, write_doc_tools, vlm_tools, gen_img_tools
from core import agent_setting as cfg
from utils.general_utils.loggers import logger
from utils.langchain_utils import common_utils
from content.tools import global_tools, read_doc_tools
from content.middleware.command_middle import CommandMiddle
from content.middleware.file_middle import FileMiddle
from content.middleware.minio_middle import MinioMiddle
from content.middleware.remote_tools import RemoteToolsMiddleware
from content.middleware.run_actions import RunActionsMiddleware
from content.middleware.skills_middle import WorkspaceSkillsMiddleware
from content.workspace_backend import create_workspace_backend


class AllAgent:

    def __init__(
        self, *, model: BaseChatModel | None = None, vlm: str | PersonalModel | None = None,
        input_budget: int | None = None, checkpointer: Checkpointer = None,
    ):
        selected_model = model if model is not None else get_llm()
        self.vlm = vlm
        skill_root = f'/{cfg.SKILL_DIR_PATH}'
        creator_path = '/builtin-skills/skill-creator/SKILL.md'
        prompt = f'''
        你是一个通用智能体，回答用户用中文。

        涉及到当前时间的工具请使用get_current_time
        文件处理规则：
        - 新建文件时直接使用工作区目标路径，例如 /示例数据.xlsx。
        - 根据输入和交付格式读取对应的内置文档 SKILL.md（可先读前 24 行），启用 read_document 和 create_document。
          主 Agent 用它们按指定范围读取或直接创建 PDF、PPTX、XLSX、DOCX。
          XLSX 转 PPTX 时读取两类 Skill。无附件时可根据当前对话生成文档。
        - 扫描 PDF OCR、模板 PPTX、XLSX 公式重算和保留排版的 DOCX 编辑使用 execute_document。
          在同一次容器调用内完成脚本的配套步骤，声明全部输入和正式输出。默认另存，只有用户明确要求才设置 overwrite。
          若工具返回未验证的公式单元格，将位置和未验证状态告知用户。
        - PPTX、DOCX 交付前按对应 Skill 用 inspect_document_layout 检查每页版面。发现缺陷先修订，再检查修订的页。
          质检图随文档版本显示。仅在用户明确要求单独截图时使用 export_document_screenshot，并保留正式文档交付。
          渲染或图像模型不可用时说明未完成视觉质检。
        - 读取旧格式和其他文件使用 get_file_content。需要传统 Markdown 富文本转换时可使用 convert_file。
        - 目录结构消息只是环境信息，不是新任务

        Skill 的 name 不是工具名称，匹配任务时先用 read_file 读取列表给出的 SKILL.md，并按其目录解析配套文件的相对路径。
        会话 Skill 存放在 {skill_root}。{PERSONAL_SKILLS_PATH} 下的个人 Skill 只读，可用 copy_skill_asset 将模板复制到会话工作区后编辑。
        内置文档 Skill 的脚本只能在一次性容器内使用。其他 Skill 的配套文件作为资料使用。
        用户要求制作或更新 Skill 时，先读取 {creator_path}。

        直接如实回答用户
        '''

        backend = create_workspace_backend()
        skills = [PERSONAL_SKILLS_PATH, f'{skill_root}/', '/builtin-skills/']
        budget = [ModelBudget(selected_model, backend, input_budget)] if input_budget is not None else []
        subagents = self._get_subagent(selected_model, budget)
        if subagents:
            prompt += '''
             仅在用户明确要求旧版 Excel 兼容流程时委派给 excel-agent，并提供工作区路径。
             '''

        middleware: list[AgentMiddleware[Any, Any, Any]] = [
            RemoteToolsMiddleware(),
            *budget,
            TodoListMiddleware(),
            FileMiddle(),
            MinioMiddle(),
            wait_rate_limit,
            CommandMiddle(),
            RunActionsMiddleware(),
            WorkspaceSkillsMiddleware(
                backend=backend, sources=skills,
                tools=[document_tools.read_document, document_tools.create_document, document_execution.execute_document,
                       inspect_document_layout_tool(self.vlm), export_document_screenshot],
            ),
        ]
        self.agent = create_deep_agent(
            model=selected_model,
            checkpointer=checkpointer,
            subagents=subagents,
            tools=self._get_tools(), # 工具函数列表
            backend=backend,
            skills=skills,
            system_prompt=prompt,
            middleware=middleware,
        )
        logger.info("AllAgent 初始化成功")

    def _get_subagent(self, model: BaseChatModel, budget: list[ModelBudget]):
        subs = []
        if cfg.USE_EXCEL:
            try:
                from content.subagents import excel_agent

                subs.append(excel_agent.get_agent(model, budget))
            except Exception as exc:
                logger.warning('旧版 Excel MCP 工具暂不可用：%s', type(exc).__name__)
        return subs


    def _get_tools(self):
        tools=[global_tools.get_current_time,
               read_doc_tools.get_file_content,
               copy_skill_asset,
               write_doc_tools.convert_file,
               vlm_tools.read_image_tool(self.vlm),
               gen_img_tools.generate_image,  # 配置生图工具
               global_tools.run_command
               ]
        #临时控制联网搜索
        if cfg.TAVILY_SEARCH_KEY: # 如果有TAVILY_SEARCH_KEY则添加搜索工具
            from content.mcps import travily_search
            try:
                tools.extend(travily_search.get_tools())
            except Exception as exc:
                logger.warning('Tavily 工具暂不可用：%s', type(exc).__name__)
        return tools



if __name__ == '__main__':
    agent = AllAgent().agent
    common_utils.save_graph_img(agent,'agent.png')
