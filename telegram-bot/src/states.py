from aiogram.fsm.state import State, StatesGroup

class MenuState(StatesGroup):
    additional_services = State()


class PassState(StatesGroup):
    waiting_for_type = State()  # Taxi, Guest, etc.
    waiting_for_value = State()  # car plate number


class SecurityState(StatesGroup):
    waiting_for_full_search = State()

class ParkingState(StatesGroup):
    waiting_for_plate = State()


class BroadcastState(StatesGroup):
    waiting_for_text = State()
    waiting_for_confirmation = State()


class CarComplaintState(StatesGroup):
    waiting_for_confirmation = State()
