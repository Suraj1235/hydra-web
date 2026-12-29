"""Product data of the three shop instances (cellar is used only by held-out tasks)."""

from __future__ import annotations

from typing import NamedTuple


class Product(NamedTuple):
    sku: str
    name: str
    category: str
    base: float
    description: str


NORTHWIND: tuple[Product, ...] = (
    Product("aurora-mug", "Aurora Ceramic Mug", "kitchen", 14.5, "Stoneware mug, 350 ml, dishwasher safe."),
    Product("aurora-kettle", "Aurora Pro Kettle", "kitchen", 59.0, "Electric kettle, 1.7 l, temperature control."),
    Product("cast-skillet", "Cast Iron Skillet", "kitchen", 42.0, "Pre-seasoned 26 cm skillet."),
    Product("santoku-knife", "Santoku Knife", "kitchen", 38.0, "17 cm stainless blade."),
    Product("burr-grinder", "Burr Coffee Grinder", "kitchen", 64.0, "Conical burr grinder, 15 settings."),
    Product("trail-bottle", "Trail Water Bottle", "outdoor", 19.0, "Insulated steel bottle, 750 ml."),
    Product("camp-stove", "Pocket Camp Stove", "outdoor", 45.0, "Folding gas stove for backpacking."),
    Product("merino-socks", "Merino Hiking Socks", "outdoor", 17.5, "Cushioned merino blend."),
    Product("summit-headlamp", "Summit Headlamp", "outdoor", 29.0, "350 lumen rechargeable headlamp."),
    Product("rain-shell", "Packable Rain Shell", "outdoor", 89.0, "Waterproof, packs into its pocket."),
    Product("field-compass", "Field Compass", "outdoor", 12.0, "Baseplate compass with magnifier."),
    Product("ridge-tarp", "Ridge Tarp 3x3", "outdoor", 33.0, "Ripstop tarp with guy lines."),
    Product("thermos-jar", "Thermos Food Jar", "outdoor", 27.0, "Keeps food hot for 6 hours."),
    Product("desk-lamp", "Arc Desk Lamp", "office", 35.0, "Dimmable LED lamp."),
    Product("dot-notebook", "Dot Grid Notebook", "office", 9.5, "A5, 192 pages."),
    Product("gel-pens", "Gel Pen Set", "office", 24.0, "Ten fine-tip colours."),
    Product("monitor-stand", "Oak Monitor Stand", "office", 49.0, "Solid oak with cable slot."),
    Product("olive-oil-1l", "Olive Oil 1 L", "pantry", 15.5, "Extra virgin olive oil."),
    Product("ethiopia-beans-1kg", "Ethiopian Coffee Beans 1 kg", "pantry", 27.0, "Washed Yirgacheffe."),
)

PANTRY: tuple[Product, ...] = (
    Product("olive-oil-1l", "Olive Oil 1 L", "oils", 16.0, "Extra virgin, cold pressed."),
    Product("rapeseed-oil-1l", "Rapeseed Oil 1 L", "oils", 6.5, "Neutral frying oil."),
    Product("ethiopia-beans-1kg", "Ethiopian Coffee Beans 1 kg", "coffee", 25.0, "Single origin, medium roast."),
    Product("colombia-beans-1kg", "Colombian Coffee Beans 1 kg", "coffee", 23.0, "Chocolate notes."),
    Product("oat-milk-1l", "Oat Milk 1 L", "dairy-free", 2.6, "Barista edition."),
    Product("soy-milk-1l", "Soy Milk 1 L", "dairy-free", 2.3, "Unsweetened."),
    Product("basmati-5kg", "Basmati Rice 5 kg", "staples", 13.0, "Aged basmati."),
    Product("spaghetti-1kg", "Spaghetti 1 kg", "staples", 3.4, "Bronze-cut."),
    Product("honey-500g", "Alpine Honey 500 g", "staples", 9.0, "From the Valais."),
    Product("dark-choc", "Dark Chocolate 70% 200 g", "staples", 4.2, "Swiss made."),
)

CELLAR: tuple[Product, ...] = (
    Product("apple-cider", "Orchard Apple Cider 750 ml", "cider", 11.0, "Dry sparkling cider."),
    Product("pear-cider", "Perry Pear Cider 750 ml", "cider", 12.5, "Lightly sweet."),
    Product("elderflower", "Elderflower Cordial 500 ml", "soft", 8.0, "Makes 5 litres."),
    Product("ginger-beer", "Ginger Beer 6-pack", "soft", 13.0, "Fiery and dry."),
    Product("grape-juice", "Red Grape Juice 1 L", "juice", 6.0, "Cloudy, not from concentrate."),
    Product("quince-juice", "Quince Juice 1 L", "juice", 7.5, "Small batch."),
    Product("tonic-set", "Tonic Water Sampler", "soft", 15.0, "Four flavours."),
    Product("cellar-glass", "Tasting Glass Set", "extras", 21.0, "Six stemmed glasses."),
)

# Grocer coffee subscriptions for the "choose among offers" tasks: (id, name, CHF per month, kg per month).
OFFERS: tuple[tuple[str, str, float, float], ...] = (
    ("starter", "Starter Box", 14.0, 0.5),
    ("kitchen", "Kitchen Crate", 25.0, 1.0),
    ("roaster", "Roaster's Choice", 39.0, 1.5),
    ("office", "Office Sack", 46.0, 2.0),
    ("premium", "Premium Reserve", 36.0, 1.0),
)

REVIEW_POOL: tuple[str, ...] = (
    "Does what it says. Happy with it.",
    "Good quality for the price.",
    "Arrived quickly and well packed.",
    "Sturdy, though smaller than I expected.",
    "Bought a second one as a gift.",
    "Nice design, works fine so far.",
)
