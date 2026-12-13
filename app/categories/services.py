# python imports
import logging

# project imports
from external.database import db
from app.libs.session import read_scope, session_scope
from app.libs.pagination import Paginator
from app.libs.errors import NotFoundError, ValidationError, APIError

# app imports
from .models import Category, ProductCategory, Tag, ProductTag

logger = logging.getLogger(__name__)


class CategoryService:
    @staticmethod
    def get_category_tree():
        """Get hierarchical category structure"""
        with session_scope() as session:
            root_categories = (
                session.query(Category)
                .filter(Category.parent_id.is_(None), Category.is_active.is_(True))
                .all()
            )

            def build_tree(category):
                return {
                    "id": category.id,
                    "name": category.name,
                    "slug": category.slug,
                    "image_url": category.image_url,
                    "children": [
                        build_tree(child)
                        for child in sorted(
                            [c for c in category.children if c.is_active],
                            key=lambda x: x.name,
                        )
                    ],
                }

            return [build_tree(cat) for cat in root_categories]

    @staticmethod
    def get_category(category_id):
        """Get single category with products"""
        with session_scope() as session:
            category = (
                session.query(Category)
                .options(
                    db.joinedload(Category.products).joinedload(ProductCategory.product)
                )
                .get(category_id)
            )

            if not category:
                raise NotFoundError("Category not found")

            return category

    @staticmethod
    def get_category_products(category_id, page=1, per_page=20):
        """Get paginated products in category"""
        # read_scope, not session_scope: the payload is serialised after this
        # returns, and a commit would expire every loaded product and turn
        # the eager loads below back into one query per row.
        with read_scope() as session:
            # Verify category exists
            category = session.query(Category).get(category_id)
            if not category:
                raise NotFoundError("Category not found")

            # Build query for products in category
            from app.products.models import Product
            from app.users.models import Seller

            base_query = (
                session.query(Product)
                .join(ProductCategory)
                .filter(
                    ProductCategory.category_id == category_id,
                    Product.status == Product.Status.ACTIVE,
                )
                .options(
                    db.joinedload(Product.categories),
                    # Was joinedload(db.relationship("Seller").user): a fresh,
                    # unmapped relationship has no `.user`, so every call
                    # raised AttributeError('user') and the endpoint was a
                    # permanent 500.
                    db.joinedload(Product.seller).joinedload(Seller.user),
                )
            )

            # Apply pagination
            paginator = Paginator(base_query, page=page, per_page=per_page)
            result = paginator.paginate({})

            return {
                "category": category,
                "products": result["items"],
                "pagination": {
                    "page": result["page"],
                    "per_page": result["per_page"],
                    "total_items": result["total_items"],
                    "total_pages": result["total_pages"],
                },
            }

    @staticmethod
    def create_category(category_data):
        """Create new category"""
        with session_scope() as session:
            # Check if category with same name exists
            existing = (
                session.query(Category).filter_by(name=category_data["name"]).first()
            )
            if existing:
                raise ValidationError("Category with this name already exists")

            category = Category(
                name=category_data["name"],
                description=category_data.get("description"),
                parent_id=category_data.get("parent_id"),
                is_active=category_data.get("is_active", True),
            )
            session.add(category)
            session.flush()  # Get the ID
            return category

    @staticmethod
    def update_category(category_id, update_data):
        """Update category details"""
        with session_scope() as session:
            category = session.query(Category).get(category_id)
            if not category:
                raise NotFoundError("Category not found")

            # Check if name is being updated and if it conflicts
            if "name" in update_data and update_data["name"] != category.name:
                existing = (
                    session.query(Category).filter_by(name=update_data["name"]).first()
                )
                if existing:
                    raise ValidationError("Category with this name already exists")

            for key, value in update_data.items():
                if hasattr(category, key):
                    setattr(category, key, value)

            return category


class TagService:
    @staticmethod
    def get_popular_tags(limit=20):
        """Get most used tags"""
        # Ranked by how many products carry the tag. This used
        # array_length(Tag.products, 1), which hands Postgres a relationship as
        # if it were an array column and failed on every call.
        with read_scope() as session:
            usage = db.func.count(ProductTag.product_id)
            return (
                session.query(Tag)
                .outerjoin(ProductTag, ProductTag.tag_id == Tag.id)
                .group_by(Tag.id)
                .order_by(usage.desc(), Tag.name.asc())
                .limit(limit)
                .all()
            )

    @staticmethod
    def create_tag(tag_data):
        """Create new product tag"""
        with session_scope() as session:
            # Check if tag with same name exists
            existing = session.query(Tag).filter_by(name=tag_data["name"]).first()
            if existing:
                raise ValidationError("Tag with this name already exists")

            tag = Tag(name=tag_data["name"], description=tag_data.get("description"))
            session.add(tag)
            session.flush()  # Get the ID
            return tag

    @staticmethod
    def tag_product(product_id, tag_id):
        """Add tag to product"""
        with session_scope() as session:
            existing = (
                session.query(ProductTag)
                .filter_by(product_id=product_id, tag_id=tag_id)
                .first()
            )

            if not existing:
                product_tag = ProductTag(product_id=product_id, tag_id=tag_id)
                session.add(product_tag)

            return True
