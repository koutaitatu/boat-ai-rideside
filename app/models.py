from pydantic import BaseModel, Field, field_validator
from typing import Optional

class Boat(BaseModel):
    boat: int = Field(ge=1, le=6)
    racer: str = ""
    racer_number: Optional[int] = Field(default=None, ge=1)
    racer_grade: Optional[str] = None
    racer_win_rate: float = Field(default=0, ge=0)
    local_win_rate: float = Field(default=0, ge=0)
    motor_win_rate: float = Field(default=0, ge=0)
    boat_win_rate: float = Field(default=0, ge=0)
    national_top2_rate: Optional[float] = Field(default=None, ge=0, le=100)
    national_top3_rate: Optional[float] = Field(default=None, ge=0, le=100)
    local_top2_rate: Optional[float] = Field(default=None, ge=0, le=100)
    local_top3_rate: Optional[float] = Field(default=None, ge=0, le=100)
    motor_top2_rate: Optional[float] = Field(default=None, ge=0, le=100)
    motor_top3_rate: Optional[float] = Field(default=None, ge=0, le=100)
    boat_top2_rate: Optional[float] = Field(default=None, ge=0, le=100)
    boat_top3_rate: Optional[float] = Field(default=None, ge=0, le=100)
    course_win_rate: float = Field(default=0, ge=0)
    entry_course_win_rate: Optional[float] = Field(default=None, ge=0, le=100)
    entry_course_win_starts: Optional[int] = Field(default=None, ge=0)
    exhibition_time: Optional[float] = Field(default=None, gt=0)
    start_timing: Optional[float] = None
    course_number: Optional[int] = Field(default=None, ge=1, le=6)
    entry_course_top3_rate: Optional[float] = Field(default=None, ge=0, le=100)
    entry_course_average_st: Optional[float] = Field(default=None, gt=0)
    entry_course_start_order: Optional[float] = Field(default=None, gt=0)
    official_course_history_status: Optional[str] = None
    weight: Optional[float] = Field(default=None, gt=0)
    weight_adjustment: Optional[float] = None
    tilt_adjustment: Optional[float] = None
    propeller: Optional[str] = None
    parts: list[dict] = Field(default_factory=list)

class Race(BaseModel):
    venue: str
    race_no: int = Field(ge=1, le=12)
    race_date: Optional[str] = None
    boats: list[Boat]

    @field_validator("boats")
    @classmethod
    def validate_six_boats(cls, boats):
        if len(boats) != 6 or {b.boat for b in boats} != set(range(1, 7)):
            raise ValueError("boats must contain exactly boat numbers 1 through 6")
        return boats

class AnalyzeRequest(BaseModel):
    race: Race
    heads: list[int] = Field(min_length=1)
    odds: dict[str, float] = Field(default_factory=dict)
    target_combined_odds: float = Field(default=2.0, gt=1.0)

    @field_validator("heads")
    @classmethod
    def validate_heads(cls, heads):
        if any(h not in range(1, 7) for h in heads) or len(set(heads)) != len(heads):
            raise ValueError("heads must be unique boat numbers from 1 to 6")
        return heads
