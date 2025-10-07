from aiogram.fsm.state import State, StatesGroup

class ProfileFSM(StatesGroup):
    LANGUAGE = State()
    NAME = State()
    COMPANY = State()
    POSITION = State()
    COUNTRY = State()   
    INDUSTRY = State()
    PHOTO = State()
    NOTIFY = State()

class EditFSM(StatesGroup):
    CHOOSING = State()
    NAME = State()
    COMPANY = State()
    POSITION = State()
    COUNTRY = State()
    INDUSTRY = State()
    WAITING_VALUE = State()
    PHOTO = State()


class ProgrammeFSM(StatesGroup):
    RU_DAY1 = State()
    RU_DAY2 = State()
    EN_DAY1 = State()
    EN_DAY2 = State()

class SearchState(StatesGroup):
    text = State()          # активный поиск по имени/компании

class MeetState(StatesGroup):
    wait_details = State()  # ждём "место, время" после "Назначить"

class AdminImport(StatesGroup):
    waiting_file = State()

class AdminCreateSess(StatesGroup):
    picking_title = State()
    picking_start = State()
    picking_dur   = State()