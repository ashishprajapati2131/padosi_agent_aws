from pydantic import BaseModel, Field, ConfigDict, field_validator
from typing import List, Optional, Dict, Any, Union
from datetime import date
import datetime as _dt

class SubscriptionSchema(BaseModel):
    selected_plan: Optional[str] = ""

class InsuranceSegmentSchema(BaseModel):
    segment_type: str

class ProductExpertiseSchema(BaseModel):
    segment_type: Optional[str] = ""
    product_name: str
    expertise_level: int = 1
    is_custom: bool = False

class ServicePincodeSchema(BaseModel):
    pincode: str
    city_name: str
    selected_areas: List[str] = []
    postal_data: Optional[Any] = []

class FamilyLicenseSchema(BaseModel):
    relationship: str
    license_number: Optional[str] = ""
    member_name: Optional[str] = ""
    license_type: Optional[str] = ""
    full_name: Optional[str] = ""

class PerformanceStatSchema(BaseModel):
    claims_processed: int = 0
    claims_settled: int = 0
    claims_amount: float = 0.0
    success_rate: Optional[float] = 0.0
    response_time: Optional[Union[str, int]] = "2"

class PortfolioSchema(BaseModel):
    segment_type: str
    primary_companies: Dict[str, Any] = {}
    secondary_companies: Dict[str, Any] = {}

class CareerTimelineSchema(BaseModel):
    id: Optional[int] = None
    month: Optional[str] = ""
    year: Any
    type: str = "Career Event"
    event_text: Optional[str] = ""
    title: Optional[str] = ""

class AchievementPhotoSchema(BaseModel):
    id: Optional[int] = 0
    photo_url: str

class LeadPreferenceSchema(BaseModel):
    leads_new_business: bool = True
    leads_portfolio_analysis: bool = True
    portfolio_charging: str = "free"
    portfolio_fee: float = 0.0
    leads_claims_support: bool = True
    claims_charging: str = "free"
    claims_fee_amount: float = 0.0
    claims_percent: Optional[float] = 0.0


class LeadPreferenceInputSchema(LeadPreferenceSchema):
    """Request-side lead preferences with bounds (responses keep LeadPreferenceSchema so old rows still load)."""
    portfolio_charging: str = Field("free", max_length=50)
    portfolio_fee: Optional[float] = Field(0.0, ge=0, le=10_000_000)
    claims_charging: str = Field("free", max_length=50)
    claims_fee_amount: Optional[float] = Field(0.0, ge=0, le=10_000_000)
    claims_percent: Optional[float] = Field(0.0, ge=0, le=100)

class AgentSchema(BaseModel):
    id: int
    status: str
    badge: Optional[str] = ""
    fullname: str
    email: str
    mobile: str
    experience_range: Optional[str] = ""
    client_base: Optional[str] = ""
    user_types: List[str] = []
    activeSubscription: Optional[SubscriptionSchema] = None
    insuranceSegments: List[InsuranceSegmentSchema] = []
    productExpertise: List[ProductExpertiseSchema] = []
    serviceableCities: List[str] = []
    familyLicenses: List[FamilyLicenseSchema] = []
    performanceStats: PerformanceStatSchema
    portfolios: List[PortfolioSchema] = []
    careerTimelines: List[CareerTimelineSchema] = []
    achievementPhotos: List[AchievementPhotoSchema] = []
    leadPreferences: Optional[LeadPreferenceSchema] = None

class SocialLinksSchema(BaseModel):
    google_business: Optional[str] = ""
    linkedin_url: Optional[str] = ""
    instagram_url: Optional[str] = ""
    facebook_url: Optional[str] = ""
    youtube_url: Optional[str] = ""

class ProfileSchema(BaseModel):
    profile_photo_url: Optional[str] = None
    display_name: Optional[str] = ""
    whatsapp: Optional[str] = ""
    languages: Optional[str] = ""
    address: Optional[str] = ""
    date_of_birth: Optional[date] = None
    pan_number: Optional[str] = ""
    license_number: Optional[str] = ""
    license_valid_till: Optional[date] = None
    irdai_license_doc: Optional[str] = None
    arn_number: Optional[str] = ""
    euin_number: Optional[str] = ""
    investment_valid_till: Optional[date] = None
    amfi_license_doc: Optional[str] = None
    investment_types: List[str] = []
    agency_name: Optional[str] = ""
    office_address: Optional[str] = ""
    service_pincodes: List[ServicePincodeSchema] = []
    has_pos_license: bool = False
    career_highlights: Optional[str] = ""
    website: Optional[str] = ""
    social_links: SocialLinksSchema

class AgentProfileResponse(BaseModel):
    success: bool = True
    agent: AgentSchema
    profile: ProfileSchema
    features_access: Dict[str, Any] = {}

    model_config = ConfigDict(from_attributes=True)

class AgentUpdateSchema(BaseModel):
    fullname: str
    email: Optional[str] = Field(
        default="",
        description="Read-only login email. A different address is rejected.",
    )
    mobile: str
    badge: Optional[str] = ""
    experience_range: Optional[str] = ""
    client_base: Optional[str] = ""
    user_types: List[str] = []
    insuranceSegments: List[InsuranceSegmentSchema] = []
    productExpertise: List[ProductExpertiseSchema] = []
    familyLicenses: List[FamilyLicenseSchema] = []
    performanceStats: PerformanceStatSchema
    portfolios: List[PortfolioSchema] = []
    careerTimelines: List[CareerTimelineSchema] = []
    achievementPhotos: List[AchievementPhotoSchema] = []
    leadPreferences: Optional[LeadPreferenceInputSchema] = None
    serviceableCities: List[str] = []

class ProfileUpdateSchema(BaseModel):
    profile_photo_url: Optional[str] = None
    display_name: Optional[str] = ""
    whatsapp: Optional[str] = ""
    languages: str
    address: str
    pan_number: Optional[str] = ""
    license_number: Optional[str] = ""
    license_valid_till: Optional[date] = None
    arn_number: Optional[str] = ""
    euin_number: Optional[str] = ""
    investment_valid_till: Optional[date] = None
    investment_types: List[str] = []
    agency_name: Optional[str] = ""
    office_address: Optional[str] = ""
    service_pincodes: List[ServicePincodeSchema] = []
    has_pos_license: bool = False
    career_highlights: Optional[str] = ""
    website: Optional[str] = ""
    social_links: SocialLinksSchema

class AgentProfileUpdateRequest(BaseModel):
    agent: AgentUpdateSchema
    profile: ProfileUpdateSchema


class BasicAgentUpdateSchema(BaseModel):
    fullname: str
    email: Optional[str] = Field(
        default="",
        description="Read-only login email. A different address is rejected.",
    )
    mobile: str


class BasicProfileUpdateSchema(BaseModel):
    display_name: Optional[str] = ""
    whatsapp: Optional[str] = ""
    languages: str
    address: str
    date_of_birth: Optional[date] = None


class BasicProfileUpdateRequest(BaseModel):
    agent: BasicAgentUpdateSchema
    profile: BasicProfileUpdateSchema


class ProfessionalAgentUpdateSchema(BaseModel):
    experience_range: Optional[str] = ""
    client_base: Optional[str] = ""
    familyLicenses: List[FamilyLicenseSchema] = []
    performanceStats: Optional[PerformanceStatSchema] = None
    leadPreferences: Optional[LeadPreferenceInputSchema] = None
    serviceableCities: List[str] = []


class ProfessionalProfileUpdateSchema(BaseModel):
    pan_number: Optional[str] = ""
    license_number: Optional[str] = ""
    license_valid_till: Optional[date] = None
    arn_number: Optional[str] = ""
    euin_number: Optional[str] = ""
    investment_valid_till: Optional[date] = None
    agency_name: Optional[str] = ""
    office_address: Optional[str] = ""
    service_pincodes: List[ServicePincodeSchema] = []
    has_pos_license: bool = False


class ProfessionalProfileUpdateRequest(BaseModel):
    agent: ProfessionalAgentUpdateSchema
    profile: ProfessionalProfileUpdateSchema


class PortfolioAgentUpdateSchema(BaseModel):
    insuranceSegments: List[InsuranceSegmentSchema] = []
    productExpertise: List[ProductExpertiseSchema] = []
    portfolios: List[PortfolioSchema] = []


class PortfolioProfileUpdateSchema(BaseModel):
    investment_types: List[str] = []


class PortfolioProfileUpdateRequest(BaseModel):
    agent: PortfolioAgentUpdateSchema
    profile: Optional[PortfolioProfileUpdateSchema] = None


class AdditionalProfileUpdateSchema(BaseModel):
    website: Optional[str] = ""
    social_links: SocialLinksSchema = SocialLinksSchema()
    career_highlights: Optional[str] = ""


class AdditionalProfileUpdateRequest(BaseModel):
    profile: AdditionalProfileUpdateSchema


class CareerTimelineItem(BaseModel):
    id: Optional[int] = None
    month: Optional[str] = ""
    year: str
    type: str = "Career Event"
    event_text: Optional[str] = ""
    title: Optional[str] = ""

class CareerTimelineCreateRequest(BaseModel):
    year: str
    title: str
    event_text: Optional[str] = ""
    month: Optional[str] = ""
    type: str = "Career Event"


class CareerTimelineWriteRequest(BaseModel):
    """Body of POST / PUT /profile/career-timeline (the fields the service reads)."""
    model_config = ConfigDict(coerce_numbers_to_str=True)  # older app builds may send month as a number
    year: Optional[Union[int, str]] = None
    month: Optional[str] = Field(None, max_length=50)
    type: Optional[str] = Field(None, max_length=255)
    title: Optional[str] = Field(None, max_length=2000)
    event_text: Optional[str] = Field(None, max_length=2000)
    suggestion_key: Optional[str] = Field(None, max_length=50)
    key: Optional[str] = Field(None, max_length=50)

    @field_validator("year")
    @classmethod
    def _year_in_range(cls, v):
        if v is None:
            return v
        try:
            year = int(str(v).strip())
        except ValueError:
            raise ValueError("Year must be a 4-digit year.")
        if not 1950 <= year <= _dt.date.today().year + 1:
            raise ValueError(f"Year must be between 1950 and {_dt.date.today().year + 1}.")
        return str(year)


class VisibilityState(BaseModel):
    show_license_number: bool = True
    show_certificates: bool = True
    show_achievements: bool = True
    show_reviews: bool = True
    show_experience: bool = True
    show_claims_stats: bool = True
    show_client_base: bool = True
    show_ratings: bool = True
    show_languages: bool = True
    show_gallery: bool = True
    show_contact_info: bool = True
    show_social_links: bool = True


class VisibilityUpdateRequest(BaseModel):
    field: str
    value: bool


class VisibilityResponse(BaseModel):
    success: bool
    visibility: VisibilityState


class VisibilityUpdateResponse(BaseModel):
    success: bool
    field: str
    value: bool
    visibility: VisibilityState
