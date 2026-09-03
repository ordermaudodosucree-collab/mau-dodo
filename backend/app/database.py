import os
from sqlalchemy import create_engine, Column, Integer, String, DateTime, ForeignKey, func
from sqlalchemy.orm import declarative_base, sessionmaker, relationship

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./mau_dodo.db")

# Render utilise postgres:// mais SQLAlchemy a besoin de postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

if DATABASE_URL.startswith("sqlite"):
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False}
    )
else:
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=5,
        max_overflow=10
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


# ──────────────────────────────────────────
# TABLE : commandes
# ──────────────────────────────────────────
class Commande(Base):
    __tablename__ = "commandes"

    id                = Column(Integer, primary_key=True, index=True)
    reference         = Column(String, unique=True, index=True, nullable=False)  # ex: CMD-0042
    numero_commande   = Column(String, nullable=True)   # N° du bon de commande client (ex: 300043)
    client            = Column(String, nullable=False)
    email_client      = Column(String, nullable=True)
    telephone_client  = Column(String, nullable=True)
    statut            = Column(String, default="recu")  # recu | production | livraison | livre
    pdf_nom           = Column(String, nullable=True)   # nom original du fichier
    pdf_chemin        = Column(String, nullable=True)   # chemin relatif sur le serveur
    date_commande     = Column(String, nullable=True)   # date sur le bon (ex: 25/05/2026)
    date_livraison    = Column(String, nullable=True)   # date livraison impérative
    montant_total     = Column(Integer, nullable=True)
    date_reception    = Column(DateTime, default=func.now())  # date où l'email a été reçu
    date_statut       = Column(DateTime, default=func.now(), onupdate=func.now())

    produits = relationship("Produit", back_populates="commande", cascade="all, delete")


# ──────────────────────────────────────────
# TABLE : produits
# ──────────────────────────────────────────
class Produit(Base):
    __tablename__ = "produits"

    id           = Column(Integer, primary_key=True, index=True)
    commande_id  = Column(Integer, ForeignKey("commandes.id"), nullable=False)
    ean          = Column(String, nullable=True)   # code-barres EAN-13 (ex: 6091314110022)
    nom          = Column(String, nullable=False)  # ex: PATE DE FRUIT ANANAS 200G
    quantite     = Column(Integer, nullable=False) # ex: 12
    fait         = Column(Integer, default=0)      # 0 = non coché, 1 = coché

    commande = relationship("Commande", back_populates="produits")

    # ──────────────────────────────────────────
    # TABLE : stocks
    # ──────────────────────────────────────────
class Stock(Base):
    __tablename__ = "stocks"

    id = Column(Integer, primary_key=True, index=True)
    ean = Column(String, nullable=True, index=True)
    nom = Column(String, nullable=False, unique=True)
    quantite = Column(Integer, default=0)
    seuil_alerte = Column(Integer, default=50)
    date_maj = Column(DateTime, default=func.now(), onupdate=func.now())

    mouvements = relationship("MouvementStock", back_populates="stock", cascade="all, delete")

    # ──────────────────────────────────────────
    # TABLE : mouvements_stock
    # ──────────────────────────────────────────
class MouvementStock(Base):
    __tablename__ = "mouvements_stock"

    id = Column(Integer, primary_key=True, index=True)
    stock_id = Column(Integer, ForeignKey("stocks.id"), nullable=False)
    type = Column(String, nullable=False)  # "entree" | "sortie"
    quantite = Column(Integer, nullable=False)
    motif = Column(String, nullable=True)  # ex: "CMD-0042" ou "ajout manuel"
    date = Column(DateTime, default=func.now())

    stock = relationship("Stock", back_populates="mouvements")

# ──────────────────────────────────────────
# TABLE : matieres_premieres
# ──────────────────────────────────────────
class MatierePremiere(Base):
    __tablename__ = "matieres_premieres"

    id           = Column(Integer, primary_key=True, index=True)
    nom          = Column(String, nullable=False, unique=True)
    unite        = Column(String, nullable=False)  # "g" | "ml" | "kg" | "l"
    stock        = Column(Integer, default=0)
    seuil_alerte = Column(Integer, default=0)
    date_maj     = Column(DateTime, default=func.now(), onupdate=func.now())

    recettes = relationship("RecetteIngredient", back_populates="matiere_premiere")


# ──────────────────────────────────────────
# TABLE : recettes
# ──────────────────────────────────────────
class Recette(Base):
    __tablename__ = "recettes"

    id          = Column(Integer, primary_key=True, index=True)
    produit_nom = Column(String, nullable=False, unique=True)
    grammage    = Column(Integer, nullable=False)  # 100 | 200
    date_maj    = Column(DateTime, default=func.now())

    ingredients = relationship("RecetteIngredient", back_populates="recette", cascade="all, delete")


# ──────────────────────────────────────────
# TABLE : recette_ingredients
# ──────────────────────────────────────────
class RecetteIngredient(Base):
    __tablename__ = "recette_ingredients"

    id                  = Column(Integer, primary_key=True, index=True)
    recette_id          = Column(Integer, ForeignKey("recettes.id"), nullable=False)
    matiere_premiere_id = Column(Integer, ForeignKey("matieres_premieres.id"), nullable=False)
    quantite            = Column(Integer, nullable=False)  # quantite pour 1 unite

    recette          = relationship("Recette", back_populates="ingredients")
    matiere_premiere = relationship("MatierePremiere", back_populates="recettes")

# ──────────────────────────────────────────
# Création des tables au démarrage
# ──────────────────────────────────────────
def init_db():
    Base.metadata.create_all(bind=engine)


# ──────────────────────────────────────────
# Dépendance FastAPI
# ──────────────────────────────────────────
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()