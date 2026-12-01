from deepagents.middleware import SkillsMiddleware
from deepagents.middleware.skills import SkillsStateUpdate
from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_config

from content.middleware.run_actions import current_actions

DOCUMENT_SKILL_DESCRIPTIONS = {
    '/builtin-skills/pdf/SKILL.md': '读取 PDF 页和生成 PDF 报告。',
    '/builtin-skills/pptx/SKILL.md': '处理 PowerPoint、PPTX 或幻灯片。',
    '/builtin-skills/xlsx/SKILL.md': '读取 Excel 工作表范围或创建 XLSX 工作簿。',
    '/builtin-skills/docx/SKILL.md': '读取或创建 Word（DOCX）报告及其他文档。',
}


def _configure_document_skills(loaded: SkillsStateUpdate | None) -> SkillsStateUpdate | None:
    if loaded is None:
        return None
    for skill in loaded.get('skills_metadata') or []:
        if description := DOCUMENT_SKILL_DESCRIPTIONS.get(skill['path']):
            skill['description'] = description
            tools = 'read_document create_document execute_document export_document_screenshot'
            if skill['path'] != '/builtin-skills/xlsx/SKILL.md':
                tools += ' inspect_document_layout'
            skill['metadata'] = {**skill['metadata'], 'include_tools': tools}
    return loaded


class WorkspaceSkillsMiddleware(SkillsMiddleware):
    """在运行首次使用 Skill 或会话 Skill 变化后调用原生加载器。"""

    name = SkillsMiddleware.__name__
    # 将原生加载时机移到 before_model，避免首轮重复扫描。
    before_agent = AgentMiddleware.before_agent  # ty: ignore[incompatible-method-override]
    abefore_agent = AgentMiddleware.abefore_agent  # ty: ignore[incompatible-method-override]

    def before_model(self, state, runtime):
        loaded = {}
        actions = current_actions.get()
        if actions is None or actions.loaded_skills_revision != actions.skills_revision:
            revision = actions.skills_revision if actions is not None else None
            loaded = _configure_document_skills(
                super().before_agent({**state, 'skills_metadata': None}, runtime, get_config()),
            ) or {}
            if actions is not None:
                actions.loaded_skills_revision = revision
        pinned = super().before_model({**state, **loaded}, runtime) or {}
        return {**loaded, **pinned}

    async def abefore_model(self, state, runtime):
        loaded = {}
        actions = current_actions.get()
        if actions is None or actions.loaded_skills_revision != actions.skills_revision:
            revision = actions.skills_revision if actions is not None else None
            loaded = _configure_document_skills(
                await super().abefore_agent({**state, 'skills_metadata': None}, runtime, get_config()),
            ) or {}
            if actions is not None:
                actions.loaded_skills_revision = revision
        pinned = await super().abefore_model({**state, **loaded}, runtime) or {}
        return {**loaded, **pinned}
