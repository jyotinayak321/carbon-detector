from fastapi import FastAPI, APIRouter, HTTPException, Depends, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional
import uuid
from datetime import datetime, timedelta
from datetime import date as date_type
from enum import Enum
import jwt
import bcrypt
from email_validator import validate_email, EmailNotValidError
from contextlib import asynccontextmanager
import uvicorn


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# JWT Configuration
JWT_SECRET = os.environ.get('JWT_SECRET', 'your-secret-key-change-in-production')
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_HOURS = 24

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# Create the main app without a prefix
app = FastAPI()

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Security
security = HTTPBearer()

# Password hashing
def hash_password(password: str) -> str:
    """Hash a password using bcrypt"""
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode('utf-8'), salt)
    return hashed.decode('utf-8')

def verify_password(password: str, hashed: str) -> bool:
    """Verify a password against its hash"""
    return bcrypt.checkpw(password.encode('utf-8'), hashed.encode('utf-8'))

def create_access_token(user_id: str, email: str) -> str:
    """Create JWT access token"""
    expire = datetime.utcnow() + timedelta(hours=JWT_EXPIRATION_HOURS)
    payload = {
        "user_id": user_id,
        "email": email,
        "exp": expire,
        "iat": datetime.utcnow()
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)

def verify_token(token: str) -> dict:
    """Verify and decode JWT token"""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)) -> dict:
    """Get current authenticated user"""
    token = credentials.credentials
    payload = verify_token(token)
    
    # Verify user exists in database
    user = await db.users.find_one({"id": payload["user_id"]})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"]
    }

# Emission factors (kg CO2)
EMISSION_FACTORS = {
    "transport": {
        "car_petrol": 0.21,  # per km
        "car_diesel": 0.18,  # per km
        "public_transport": 0.05,  # per km
        "bike": 0.0,  # per km
        "walk": 0.0,  # per km
        "motorbike": 0.12,  # per km
    },
    "energy": {
        "electricity": 0.5,  # per kWh
        "heating_gas": 0.2,  # per kWh
        "heating_oil": 0.3,  # per kWh
    },
    "food": {
        "meat_meal": 3.3,  # per meal
        "vegetarian_meal": 0.9,  # per meal
        "vegan_meal": 0.6,  # per meal
        "local_food": 0.5,  # per meal
        "imported_food": 1.2,  # per meal
    }
}

# Enums
class ActivityType(str, Enum):
    transport = "transport"
    energy = "energy" 
    food = "food"

class TransportSubtype(str, Enum):
    car_petrol = "car_petrol"
    car_diesel = "car_diesel"
    public_transport = "public_transport"
    bike = "bike"
    walk = "walk"
    motorbike = "motorbike"

class EnergySubtype(str, Enum):
    electricity = "electricity"
    heating_gas = "heating_gas"
    heating_oil = "heating_oil"

class FoodSubtype(str, Enum):
    meat_meal = "meat_meal"
    vegetarian_meal = "vegetarian_meal"
    vegan_meal = "vegan_meal"
    local_food = "local_food"
    imported_food = "imported_food"

# Models
class User(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    email: str
    password_hash: str
    created_at: datetime = Field(default_factory=datetime.utcnow)
    settings: dict = Field(default_factory=dict)

class UserCreate(BaseModel):
    name: str
    email: str
    password: str

class UserLogin(BaseModel):
    email: str
    password: str

class UserResponse(BaseModel):
    id: str
    name: str
    email: str
    created_at: datetime

class AuthResponse(BaseModel):
    access_token: str
    token_type: str
    user: UserResponse

class StatusCheck(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    client_name: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)

class StatusCheckCreate(BaseModel):
    client_name: str

class Activity(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    activity_type: str
    subtype: str
    amount: float  # distance in km, energy in kWh, meals count
    unit: str  # km, kWh, meals
    date: date_type = Field(default_factory=date_type.today)
    description: Optional[str] = None
    calculated_co2: float = 0.0  # kg CO2
    created_at: datetime = Field(default_factory=datetime.utcnow)

class ActivityCreate(BaseModel):
    activity_type: str
    subtype: str
    amount: float
    description: Optional[str] = None
    date: Optional[date_type] = None

class BulkActivityCreate(BaseModel):
    activities: List[ActivityCreate]

class DashboardSummary(BaseModel):
    total_co2_today: float
    total_co2_week: float  
    total_co2_month: float
    breakdown_by_category: dict
    recent_activities: List[Activity]
    daily_trend: List[dict]
    user_stats: dict

def calculate_co2_emissions(activity_type: str, subtype: str, amount: float) -> float:
    """Calculate CO2 emissions based on activity type and amount"""
    try:
        emission_factor = EMISSION_FACTORS[activity_type][subtype]
        return round(emission_factor * amount, 3)
    except KeyError:
        return 0.0

def get_unit_for_activity(activity_type: str, subtype: str) -> str:
    """Get appropriate unit for activity type"""
    if activity_type == "transport":
        return "km"
    elif activity_type == "energy":
        return "kWh"
    elif activity_type == "food":
        return "meals"
    return "units"

# Authentication Routes
@api_router.post("/auth/signup", response_model=AuthResponse)
async def signup(user_input: UserCreate):
    """Register a new user"""
    try:
        # Validate email format
        validate_email(user_input.email)
    except EmailNotValidError:
        raise HTTPException(status_code=400, detail="Invalid email format")
    
    # Check if user already exists
    existing_user = await db.users.find_one({"email": user_input.email})
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Validate password strength
    if len(user_input.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long")
    
    # Create new user
    password_hash = hash_password(user_input.password)
    user = User(
        name=user_input.name,
        email=user_input.email,
        password_hash=password_hash
    )
    
    # Convert to dict and handle datetime serialization
    user_dict = user.dict()
    if isinstance(user_dict['created_at'], datetime):
        user_dict['created_at'] = user_dict['created_at'].isoformat()
    
    # Save to database
    await db.users.insert_one(user_dict)
    
    # Create access token
    access_token = create_access_token(user.id, user.email)
    
    # Return response
    user_response = UserResponse(
        id=user.id,
        name=user.name,
        email=user.email,
        created_at=user.created_at
    )
    
    return AuthResponse(
        access_token=access_token,
        token_type="bearer",
        user=user_response
    )

@api_router.post("/auth/login", response_model=AuthResponse)
async def login(user_input: UserLogin):
    """Authenticate user and return access token"""
    # Find user by email
    user_data = await db.users.find_one({"email": user_input.email})
    if not user_data:
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Verify password
    if not verify_password(user_input.password, user_data["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Create access token
    access_token = create_access_token(user_data["id"], user_data["email"])
    
    # Convert datetime if needed
    created_at = user_data["created_at"]
    if isinstance(created_at, str):
        created_at = datetime.fromisoformat(created_at)
    
    # Return response
    user_response = UserResponse(
        id=user_data["id"],
        name=user_data["name"],
        email=user_data["email"],
        created_at=created_at
    )
    
    return AuthResponse(
        access_token=access_token,
        token_type="bearer",
        user=user_response
    )

@api_router.get("/auth/me", response_model=UserResponse)
async def get_current_user_info(current_user: dict = Depends(get_current_user)):
    """Get current user information"""
    user_data = await db.users.find_one({"id": current_user["id"]})
    
    created_at = user_data["created_at"]
    if isinstance(created_at, str):
        created_at = datetime.fromisoformat(created_at)
    
    return UserResponse(
        id=user_data["id"],
        name=user_data["name"],
        email=user_data["email"],
        created_at=created_at
    )

# API Routes
@api_router.get("/")
async def root():
    return {"message": "EcoTrack API - Track your environmental impact!"}

@api_router.post("/status", response_model=StatusCheck)
async def create_status_check(input: StatusCheckCreate):
    status_dict = input.dict()
    status_obj = StatusCheck(**status_dict)
    _ = await db.status_checks.insert_one(status_obj.dict())
    return status_obj

@api_router.get("/status", response_model=List[StatusCheck])
async def get_status_checks():
    status_checks = await db.status_checks.find().to_list(1000)
    return [StatusCheck(**status_check) for status_check in status_checks]

@api_router.post("/activities", response_model=Activity)
async def create_activity(activity_input: ActivityCreate, current_user: dict = Depends(get_current_user)):
    """Create a single activity for the authenticated user"""
    # Calculate CO2 emissions
    calculated_co2 = calculate_co2_emissions(
        activity_input.activity_type, 
        activity_input.subtype, 
        activity_input.amount
    )
    
    # Get appropriate unit
    unit = get_unit_for_activity(activity_input.activity_type, activity_input.subtype)
    
    # Create activity object
    activity_data = activity_input.dict()
    if activity_data.get('date') is None:
        activity_data['date'] = date_type.today()
    
    activity = Activity(
        **activity_data,
        user_id=current_user["id"],
        calculated_co2=calculated_co2,
        unit=unit
    )
    
    # Convert to dict and handle date serialization
    activity_dict = activity.dict()
    if isinstance(activity_dict['date'], date_type):
        activity_dict['date'] = activity_dict['date'].isoformat()
    if isinstance(activity_dict['created_at'], datetime):
        activity_dict['created_at'] = activity_dict['created_at'].isoformat()
    
    # Save to database
    await db.activities.insert_one(activity_dict)
    return activity

@api_router.post("/activities/bulk", response_model=List[Activity])
async def create_bulk_activities(bulk_input: BulkActivityCreate, current_user: dict = Depends(get_current_user)):
    """Create multiple activities for the authenticated user"""
    created_activities = []
    
    for activity_input in bulk_input.activities:
        # Calculate CO2 emissions
        calculated_co2 = calculate_co2_emissions(
            activity_input.activity_type, 
            activity_input.subtype, 
            activity_input.amount
        )
        
        # Get appropriate unit
        unit = get_unit_for_activity(activity_input.activity_type, activity_input.subtype)
        
        # Create activity object
        activity_data = activity_input.dict()
        if activity_data.get('date') is None:
            activity_data['date'] = date_type.today()
        
        activity = Activity(
            **activity_data,
            user_id=current_user["id"],
            calculated_co2=calculated_co2,
            unit=unit
        )
        
        # Convert to dict and handle date serialization
        activity_dict = activity.dict()
        if isinstance(activity_dict['date'], date_type):
            activity_dict['date'] = activity_dict['date'].isoformat()
        if isinstance(activity_dict['created_at'], datetime):
            activity_dict['created_at'] = activity_dict['created_at'].isoformat()
        
        # Save to database
        await db.activities.insert_one(activity_dict)
        created_activities.append(activity)
    
    return created_activities

@api_router.get("/activities", response_model=List[Activity])
async def get_activities(current_user: dict = Depends(get_current_user), limit: int = 50):
    """Get activities for the authenticated user"""
    activities = await db.activities.find(
        {"user_id": current_user["id"]}
    ).sort("created_at", -1).limit(limit).to_list(limit)
    
    # Convert string dates back to date objects for Pydantic
    for activity in activities:
        if isinstance(activity.get('date'), str):
            activity['date'] = date_type.fromisoformat(activity['date'])
        if isinstance(activity.get('created_at'), str):
            activity['created_at'] = datetime.fromisoformat(activity['created_at'])
    
    return [Activity(**activity) for activity in activities]

@api_router.delete("/activities/{activity_id}")
async def delete_activity(activity_id: str, current_user: dict = Depends(get_current_user)):
    """Delete an activity for the authenticated user"""
    result = await db.activities.delete_one({
        "id": activity_id,
        "user_id": current_user["id"]
    })
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Activity not found")
    
    return {"message": "Activity deleted successfully"}

@api_router.get("/dashboard/summary", response_model=DashboardSummary)
async def get_dashboard_summary(current_user: dict = Depends(get_current_user)):
    """Get dashboard summary for the authenticated user"""
    user_id = current_user["id"]
    today = date_type.today()
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    
    # Get activities for different periods
    activities_today = await db.activities.find({
        "user_id": user_id,
        "date": today.isoformat()
    }).to_list(1000)
    
    activities_week = await db.activities.find({
        "user_id": user_id,
        "date": {"$gte": week_start.isoformat()}
    }).to_list(1000)
    
    activities_month = await db.activities.find({
        "user_id": user_id,
        "date": {"$gte": month_start.isoformat()}
    }).to_list(1000)
    
    # Calculate totals
    total_co2_today = sum(act.get("calculated_co2", 0) for act in activities_today)
    total_co2_week = sum(act.get("calculated_co2", 0) for act in activities_week)
    total_co2_month = sum(act.get("calculated_co2", 0) for act in activities_month)
    
    # Calculate breakdown by category
    breakdown = {"transport": 0, "energy": 0, "food": 0}
    for activity in activities_month:
        category = activity.get("activity_type", "")
        breakdown[category] = breakdown.get(category, 0) + activity.get("calculated_co2", 0)
    
    # Get recent activities
    recent_activities_data = await db.activities.find({
        "user_id": user_id
    }).sort("created_at", -1).limit(5).to_list(5)
    
    # Convert string dates back to date objects for Pydantic
    for activity in recent_activities_data:
        if isinstance(activity.get('date'), str):
            activity['date'] = date_type.fromisoformat(activity['date'])
        if isinstance(activity.get('created_at'), str):
            activity['created_at'] = datetime.fromisoformat(activity['created_at'])
    
    recent_activities = [Activity(**act) for act in recent_activities_data]
    
    # Calculate daily trend for the past 7 days
    daily_trend = []
    for i in range(7):
        day = today - timedelta(days=i)
        day_activities = await db.activities.find({
            "user_id": user_id,
            "date": day.isoformat()
        }).to_list(1000)
        daily_co2 = sum(act.get("calculated_co2", 0) for act in day_activities)
        daily_trend.append({
            "date": day.isoformat(),
            "co2": round(daily_co2, 2)
        })
    
    daily_trend.reverse()  # Show oldest to newest
    
    # Calculate user stats
    total_activities = len(activities_month)
    avg_daily_co2 = total_co2_month / 30 if total_co2_month > 0 else 0
    
    user_stats = {
        "total_activities_month": total_activities,
        "avg_daily_co2": round(avg_daily_co2, 2),
        "days_tracked": len([day for day in daily_trend if day["co2"] > 0]),
        "best_day_co2": min([day["co2"] for day in daily_trend if day["co2"] > 0], default=0)
    }
    
    return DashboardSummary(
        total_co2_today=round(total_co2_today, 2),
        total_co2_week=round(total_co2_week, 2),
        total_co2_month=round(total_co2_month, 2),
        breakdown_by_category=breakdown,
        recent_activities=recent_activities,
        daily_trend=daily_trend,
        user_stats=user_stats
    )

@api_router.get("/emission-factors")
async def get_emission_factors():
    """Get all emission factors for reference"""
    return EMISSION_FACTORS

# Include the router in the main app
app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # startup ke liye kuch bhi add karna ho to yaha likho
    yield
    # shutdown pe db close hoga
    client.close()

app = FastAPI(lifespan=lifespan)

if __name__ == "__main__":
    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=True)
