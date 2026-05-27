from fastapi import APIRouter

router = APIRouter(prefix="/market", tags=["market"])

MOCK_INDICES = [
    {"name": "上证综指", "value": 3356.72, "change": 12.35, "change_percent": 0.37},
    {"name": "恒生指数", "value": 19845.33, "change": -89.21, "change_percent": -0.45},
    {"name": "标普500", "value": 5892.15, "change": 24.67, "change_percent": 0.42},
    {"name": "沪深300", "value": 3912.48, "change": 8.76, "change_percent": 0.22},
]

MOCK_QUOTES = [
    {"symbol": "600519", "name": "贵州茅台", "price": 1756.0, "change": 56.0, "change_percent": 3.3},
    {"symbol": "300750", "name": "宁德时代", "price": 234.5, "change": 12.8, "change_percent": 5.77},
    {"symbol": "601318", "name": "中国平安", "price": 52.3, "change": 2.1, "change_percent": 4.18},
    {"symbol": "000858", "name": "五粮液", "price": 156.8, "change": 5.2, "change_percent": 3.43},
    {"symbol": "002594", "name": "比亚迪", "price": 312.0, "change": 14.0, "change_percent": 4.7},
]


@router.get("/indices")
async def get_indices():
    return MOCK_INDICES


@router.get("/quotes")
async def get_quotes():
    return MOCK_QUOTES
