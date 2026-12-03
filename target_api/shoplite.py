"""ShopLite: a tiny demo shop API with four injectable faults (SHOPLITE_FAULTS=F1,F2,F3,F4)."""

import os
import secrets

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

FAULTS = {f.strip() for f in os.getenv("SHOPLITE_FAULTS", "").split(",") if f.strip()}

app = FastAPI(title="ShopLite", version="1.0.0")
bearer = HTTPBearer()


class Product(BaseModel):
    productId: int
    name: str
    price: float
    stock: int


class OrderItem(BaseModel):
    productId: int
    quantity: int


class Order(BaseModel):
    id: int
    owner: str
    items: list[OrderItem]
    total: float


class LoginRequest(BaseModel):
    email: str
    password: str


class LoginResponse(BaseModel):
    token: str


class RegisterResponse(BaseModel):
    email: str


class AddCartItem(BaseModel):
    productId: int = Field(examples=[1])
    quantity: int = Field(examples=[1])


class Message(BaseModel):
    ok: bool = True


STATE: dict = {}


def reset() -> None:
    STATE.clear()
    STATE.update(
        users={"alice@shoplite.test": "alice123", "bob@shoplite.test": "bob123"},
        products={
            1: {"productId": 1, "name": "Keyboard", "price": 25.0, "stock": 10},
            2: {"productId": 2, "name": "Mouse", "price": 12.5, "stock": 25},
            3: {"productId": 3, "name": "Monitor", "price": 180.0, "stock": 5},
        },
        tokens={},
        carts={},
        orders={},
        next_order=1,
    )


reset()


def current_user(cred: HTTPAuthorizationCredentials = Depends(bearer)) -> str:
    user = STATE["tokens"].get(cred.credentials)
    if not user:
        raise HTTPException(401, "Invalid token")
    return user


@app.post("/auth/register", operation_id="register", status_code=201, response_model=RegisterResponse)
def register(body: LoginRequest):
    STATE["users"][body.email] = body.password
    return {"email": body.email}


@app.post("/auth/login", operation_id="login", status_code=200, response_model=LoginResponse)
def login(body: LoginRequest):
    if STATE["users"].get(body.email) != body.password:
        raise HTTPException(401, "Bad credentials")
    token = secrets.token_hex(16)
    STATE["tokens"][token] = body.email
    return {"token": token}


@app.post("/auth/logout", operation_id="logout", status_code=200, response_model=Message)
def logout(cred: HTTPAuthorizationCredentials = Depends(bearer), user: str = Depends(current_user)):
    STATE["tokens"].pop(cred.credentials, None)
    return {"ok": True}


@app.get("/products", operation_id="list_products", status_code=200, response_model=list[Product])
def list_products():
    return list(STATE["products"].values())


@app.get("/products/{productId}", operation_id="get_product", status_code=200, response_model=Product)
def get_product(productId: int):
    if productId not in STATE["products"]:
        raise HTTPException(404, "Product not found")
    return STATE["products"][productId]


@app.post("/cart/items", operation_id="add_cart_item", status_code=201, response_model=Message)
def add_cart_item(body: AddCartItem, user: str = Depends(current_user)):
    if body.productId not in STATE["products"]:
        raise HTTPException(404, "Product not found")
    STATE["carts"].setdefault(user, []).append(body.model_dump())
    return {"ok": True}


@app.post("/orders", operation_id="create_order", status_code=201, response_model=Order)
def create_order(user: str = Depends(current_user)):
    items = STATE["carts"].get(user) or []
    if not items:
        raise HTTPException(400, "Cart is empty")
    total = 0.0
    for it in items:
        p = STATE["products"][it["productId"]]
        total += p["price"] * it["quantity"]
        # F3: stock is not decremented
        if "F3" not in FAULTS:
            p["stock"] -= it["quantity"]
    oid = STATE["next_order"]
    STATE["next_order"] += 1
    order = {"id": oid, "owner": user, "items": items, "total": round(total, 2)}
    STATE["orders"][oid] = order
    STATE["carts"][user] = []
    if "F2" in FAULTS or "F4" in FAULTS:
        body = dict(order)
        # F2: total serialised as a string instead of a number
        if "F2" in FAULTS:
            body["total"] = f"{order['total']:.2f}"
        # F4: 200 instead of the documented 201
        return JSONResponse(body, status_code=200 if "F4" in FAULTS else 201)
    return order


@app.get("/orders/{orderId}", operation_id="get_order", status_code=200, response_model=Order)
def get_order(orderId: int, user: str = Depends(current_user)):
    order = STATE["orders"].get(orderId)
    # F1: ownership check skipped -> any logged-in user can read any order
    if order is None or ("F1" not in FAULTS and order["owner"] != user):
        raise HTTPException(404, "Order not found")
    return order


@app.get("/search", operation_id="search", status_code=200, response_model=list[Product])
def search(q: str = ""):
    return [p for p in STATE["products"].values() if q.lower() in p["name"].lower()]


@app.post("/__reset", include_in_schema=False)
def reset_route():
    reset()
    return {"ok": True}


class FaultsIn(BaseModel):
    faults: list[str]


# Demo-only bug switches, so the UI can "apply a fix" and SentinelAPI can prove it worked.
@app.get("/__faults", include_in_schema=False)
def get_faults():
    return {"faults": sorted(FAULTS)}


@app.post("/__faults", include_in_schema=False)
def set_faults(body: FaultsIn):
    unknown = set(body.faults) - {"F1", "F2", "F3", "F4"}
    if unknown:
        raise HTTPException(422, f"Unknown faults {sorted(unknown)}; use F1-F4")
    FAULTS.clear()
    FAULTS.update(body.faults)
    return {"faults": sorted(FAULTS)}
