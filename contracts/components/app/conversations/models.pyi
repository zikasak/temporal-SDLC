from typing import Literal
from typing import NotRequired
from app.llm.questions import Question
from typing import TypedDict
class ConversationMessage(TypedDict):
    role: Literal['user', 'assistant']
    content: str
    attachment: NotRequired[AttachmentMetadata]
    questions: NotRequired[list[Question]]
class AttachmentMetadata(TypedDict):
    document_id: str
    filename: str
    content_type: str
    size_bytes: int
