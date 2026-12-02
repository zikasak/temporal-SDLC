from langchain_core.messages import BaseMessage
from app.conversations.models import ConversationMessage
from app.requirements.models import Requirement
from app.requirements.models import TaskKind
def interview_messages(messages: list[ConversationMessage], requirements: list[Requirement], kind: TaskKind | None, extra_guidance: str='', published: list[Requirement] | None=None, retired: list[Requirement] | None=None, components: tuple[str, ...]=...) -> list[BaseMessage]:
    """The messages sent to the LLM interviewer for one turn: a SystemMessage with the
    interviewer's instructions first (the text of kind_guidance(kind) is part of it),
    then the conversation. The instructions, with no kind recorded (kind None), tell the
    interviewer: when what needs to be done fits only one of the four kinds (new_service,
    api_change, bugfix, docs), record it at once with the set_task_kind tool without asking
    the user, and say in its reply in that turn which kind it recorded and that the user
    can change it in the chat or with the selector in the session panel; when the task
    could reasonably be more than one kind (for example a new endpoint versus a pure fix),
    ask the user with ask_user to confirm a proposed kind and call set_task_kind only
    after the user confirmed it or named another kind. Whether or not a kind is recorded,
    when the user says which kind the task is (in the chat, or by a message from the
    panel's selector), the interviewer records that kind with set_task_kind in the same
    turn without asking for confirmation. The pure helpers with_current_state and
    message_text run as they are."""
    ...
def kind_guidance(kind: TaskKind | None) -> str:
    """The kind-dependent part of the interviewer's instructions. With kind None it states
    the rules for recording the first kind as described for interview_messages (record
    without asking when the task fits one kind and report it in the reply, with the way to
    change it; ask with ask_user only when unsure; never ask when the user has named the
    kind). With a recorded kind it states that the kind is recorded, that the interviewer
    changes it with set_task_kind as soon as the user says the task is another kind, with
    no confirmation question, and gives that kind's interview guidance."""
    ...
