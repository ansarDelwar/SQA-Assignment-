from __future__ import annotations

import copy
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from jsonschema import Draft202012Validator


class PayloadSynthesisError(ValueError):
    """The discovered schema cannot support a safe deterministic payload."""


class UnsupportedSchemaError(PayloadSynthesisError):
    """The contract uses a schema construct this conservative factory cannot interpret."""


_UNSUPPORTED = {
    "if",
    "then",
    "else",
    "not",
    "patternProperties",
    "dependentSchemas",
    "unevaluatedProperties",
}


class PayloadFactory:
    """Build schema-constrained payloads from explicit values and known context.

    The factory does not infer mutation fields from error prose or API descriptions.
    Ambiguous composition and required fields with no safe value fail closed.
    """

    def build(self, schema: dict[str, Any] | None, context: dict[str, Any]) -> dict[str, Any]:
        if not schema:
            raise PayloadSynthesisError(
                "request schema unavailable; refusing to invent payload fields"
            )
        normalized = self._normalize_schema(schema, "root")
        result = self._value(normalized, context, "root")
        if not isinstance(result, dict):
            raise PayloadSynthesisError("top-level request schema is not an object")
        self.validate(normalized, result)
        return result

    def repair(
        self,
        schema: dict[str, Any] | None,
        payload: dict[str, Any],
        error: Any,
        context: dict[str, Any],
    ) -> dict[str, Any] | None:
        if not schema:
            return None
        normalized = self._normalize_schema(schema, "root")
        fresh = self.build(normalized, context)
        missing: set[str] = set()
        details = error.get("detail", error) if isinstance(error, dict) else error
        if isinstance(details, list):
            for item in details:
                if isinstance(item, dict) and item.get("type") in {"missing", "value_error.missing"}:
                    loc = item.get("loc", [])
                    if loc:
                        missing.add(str(loc[-1]))

        # Existing and LLM-suggested values are recursively projected through the
        # schema. Unknown properties cannot survive a retry.
        repaired = self.constrain(normalized, payload)
        repaired = self._fill_missing(repaired, fresh)
        repaired.update({key: fresh[key] for key in missing if key in fresh})
        if repaired != payload:
            self.validate(normalized, repaired)
            return repaired
        return None

    def constrain(
        self, schema: dict[str, Any] | None, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Drop fields not represented by the discovered schema, including nested fields."""

        if not schema or not isinstance(payload, dict):
            raise PayloadSynthesisError("cannot constrain payload without an object schema")
        normalized = self._normalize_schema(schema, "root")
        projected = self._project(normalized, payload, "root")
        if not isinstance(projected, dict):
            raise PayloadSynthesisError("top-level request schema is not an object")
        self.validate(normalized, projected)
        return projected

    def validate(self, schema: dict[str, Any], payload: Any) -> None:
        """Validate a generated/repaired value against the supported resolved schema."""

        normalized = self._normalize_schema(schema, "root")
        compatible = self._json_schema_compatible(normalized)
        errors = sorted(
            Draft202012Validator(compatible).iter_errors(payload),
            key=lambda item: list(item.absolute_path),
        )
        if errors:
            error = errors[0]
            location = ".".join(str(part) for part in error.absolute_path) or "root"
            raise PayloadSynthesisError(f"schema validation failed at {location}: {error.message}")

    @classmethod
    def _json_schema_compatible(cls, value: Any) -> Any:
        if isinstance(value, list):
            return [cls._json_schema_compatible(item) for item in value]
        if not isinstance(value, dict):
            return copy.deepcopy(value)
        result = {key: cls._json_schema_compatible(item) for key, item in value.items() if key != "nullable"}
        for keyword in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"):
            raw = result.get(keyword)
            if isinstance(raw, str):
                try:
                    result[keyword] = Decimal(raw)
                except InvalidOperation:
                    pass
        if value.get("nullable") is True:
            kind = result.get("type")
            if isinstance(kind, str):
                result["type"] = [kind, "null"]
            elif isinstance(kind, list) and "null" not in kind:
                result["type"] = [*kind, "null"]
        return result

    def _normalize_schema(self, schema: dict[str, Any], location: str) -> dict[str, Any]:
        if not isinstance(schema, dict):
            raise UnsupportedSchemaError(f"unsupported non-object schema at {location}")
        if "$ref" in schema:
            raise UnsupportedSchemaError(
                f"unresolved or external $ref at {location}; payload synthesis is disabled"
            )
        keyword = next((key for key in _UNSUPPORTED if key in schema), None)
        if keyword:
            raise UnsupportedSchemaError(
                f"unsupported schema keyword {keyword!r} at {location}"
            )
        if "allOf" in schema:
            parts = schema.get("allOf")
            if not isinstance(parts, list) or not parts:
                raise UnsupportedSchemaError(f"invalid allOf at {location}")
            merged: dict[str, Any] = {
                key: copy.deepcopy(value) for key, value in schema.items() if key != "allOf"
            }
            properties = dict(merged.get("properties", {}))
            required = list(merged.get("required", []))
            for index, part in enumerate(parts):
                child = self._normalize_schema(part, f"{location}.allOf[{index}]")
                child_type = child.get("type")
                if child_type not in (None, "object") and "properties" not in child:
                    raise UnsupportedSchemaError(
                        f"non-object allOf branch at {location}.allOf[{index}]"
                    )
                properties.update(child.get("properties", {}))
                required.extend(child.get("required", []))
                for key, value in child.items():
                    if key not in {"properties", "required"}:
                        merged.setdefault(key, value)
            if properties:
                merged["properties"] = properties
            if required:
                merged["required"] = list(dict.fromkeys(required))
            schema = merged
        return schema

    def _select_composed(
        self, schema: dict[str, Any], context: dict[str, Any], name: str
    ) -> dict[str, Any]:
        keyword = "oneOf" if "oneOf" in schema else "anyOf"
        branches = schema.get(keyword)
        if not isinstance(branches, list) or not branches:
            raise UnsupportedSchemaError(f"invalid {keyword} at {name}")
        normalized = [
            self._normalize_schema(branch, f"{name}.{keyword}[{index}]")
            for index, branch in enumerate(branches)
        ]
        non_null = [branch for branch in normalized if not self._is_null_schema(branch)]
        if len(non_null) == 1:
            return non_null[0]

        # An explicit, already typed context value can safely disambiguate the
        # common OpenAPI representation of Decimal as ``number | string``.
        field_name = name.rsplit(".", 1)[-1].split("[", 1)[0]
        desired = self._context_value(field_name, context)
        if desired is not None:
            kinds = []
            for branch in non_null:
                kind = self._kind(branch, name)
                matches = (
                    (kind == "boolean" and isinstance(desired, bool))
                    or (kind == "integer" and isinstance(desired, int) and not isinstance(desired, bool))
                    or (kind == "number" and isinstance(desired, (int, Decimal)) and not isinstance(desired, bool))
                    or (kind == "string" and isinstance(desired, str))
                    or (kind == "array" and isinstance(desired, list))
                    or (kind == "object" and isinstance(desired, dict))
                )
                if matches:
                    kinds.append(branch)
            if len(kinds) == 1:
                return kinds[0]
            if isinstance(desired, int) and not isinstance(desired, bool):
                integer = [branch for branch in kinds if self._kind(branch, name) == "integer"]
                if len(integer) == 1:
                    return integer[0]

        discriminator = schema.get("discriminator")
        if isinstance(discriminator, dict) and isinstance(discriminator.get("propertyName"), str):
            property_name = discriminator["propertyName"]
            desired = self._context_value(property_name, context)
            if desired is not None:
                matches = []
                for branch in non_null:
                    property_schema = branch.get("properties", {}).get(property_name, {})
                    choices = property_schema.get("enum", [])
                    if "const" in property_schema:
                        choices = [property_schema["const"]]
                    if any(str(choice).lower() == str(desired).lower() for choice in choices):
                        matches.append(branch)
                if len(matches) == 1:
                    return matches[0]
        raise UnsupportedSchemaError(
            f"ambiguous {keyword} at {name}; no single branch can be selected safely"
        )

    def _value(self, schema: dict[str, Any], context: dict[str, Any], name: str) -> Any:
        schema = self._normalize_schema(schema, name)
        for keyword in ("const", "example", "default"):
            if keyword in schema:
                return self._exact(copy.deepcopy(schema[keyword]))
        examples = schema.get("examples")
        if isinstance(examples, list) and examples:
            return self._exact(copy.deepcopy(examples[0]))
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            return self._enum(schema["enum"], name, context)
        if "oneOf" in schema or "anyOf" in schema:
            return self._value(self._select_composed(schema, context, name), context, name)

        kind = self._kind(schema, name)
        if kind == "null":
            return None
        if kind == "object" or "properties" in schema:
            properties = schema.get("properties", {})
            if not isinstance(properties, dict):
                raise UnsupportedSchemaError(f"object properties are invalid at {name}")
            required = schema.get("required", [])
            if not isinstance(required, list):
                raise UnsupportedSchemaError(f"required must be an array at {name}")
            missing_definitions = [key for key in required if key not in properties]
            if missing_definitions:
                raise UnsupportedSchemaError(
                    f"required properties have no schema at {name}: {', '.join(map(str, missing_definitions))}"
                )
            if not properties and isinstance(schema.get("additionalProperties"), dict):
                raise UnsupportedSchemaError(
                    f"free-form object synthesis is unsupported at {name}"
                )
            result: dict[str, Any] = {}
            for key, child in properties.items():
                if not isinstance(child, dict):
                    if key in required:
                        raise UnsupportedSchemaError(f"invalid property schema at {name}.{key}")
                    continue
                contextual = self._context_value(key, context)
                if contextual is not None:
                    result[key] = self._coerce_context(child, contextual, f"{name}.{key}")
                elif key in required or self._has_explicit_value(child):
                    result[key] = self._value(child, context, f"{name}.{key}")
            return result
        if kind == "array":
            items = schema.get("items")
            if not isinstance(items, dict) or not items:
                raise UnsupportedSchemaError(f"array items schema unavailable at {name}")
            minimum = int(schema.get("minItems", 0))
            maximum = schema.get("maxItems")
            if maximum is not None and int(maximum) < minimum:
                raise UnsupportedSchemaError(f"inconsistent array bounds at {name}")
            count = minimum if minimum > 0 else (0 if maximum == 0 else 1)
            return [self._value(items, context, f"{name}[{index}]") for index in range(count)]

        contextual = self._context_value(name.rsplit(".", 1)[-1], context)
        if contextual is not None:
            return self._coerce_context(schema, contextual, name)
        if schema.get("nullable") is True or self._allows_null_type(schema):
            return None
        raise PayloadSynthesisError(
            f"required field {name!r} has no example, default, enum, or known semantic context"
        )

    def _project(self, schema: dict[str, Any], value: Any, location: str) -> Any:
        schema = self._normalize_schema(schema, location)
        if "oneOf" in schema or "anyOf" in schema:
            # Projection cannot safely select an ambiguous branch based on API
            # error text. Use payload values only as explicit discriminator context.
            context = value if isinstance(value, dict) else {}
            schema = self._select_composed(schema, context, location)
        kind = self._kind(schema, location)
        if (kind == "object" or "properties" in schema) and isinstance(value, dict):
            properties = schema.get("properties", {})
            return {
                key: self._project(child, item, f"{location}.{key}")
                for key, item in value.items()
                if key in properties and isinstance((child := properties[key]), dict)
            }
        if kind == "array" and isinstance(value, list):
            items = schema.get("items")
            if not isinstance(items, dict):
                raise UnsupportedSchemaError(f"array items schema unavailable at {location}")
            return [self._project(items, item, f"{location}[]") for item in value]
        return self._coerce_context(schema, value, location)

    @classmethod
    def _fill_missing(cls, current: Any, fresh: Any) -> Any:
        if isinstance(current, dict) and isinstance(fresh, dict):
            result = dict(current)
            for key, value in fresh.items():
                result[key] = (
                    cls._fill_missing(result[key], value) if key in result else copy.deepcopy(value)
                )
            return result
        if isinstance(current, list) and isinstance(fresh, list):
            result = list(current)
            for index, value in enumerate(fresh):
                if index < len(result):
                    result[index] = cls._fill_missing(result[index], value)
                else:
                    result.append(copy.deepcopy(value))
            return result
        return current

    @staticmethod
    def _has_explicit_value(schema: dict[str, Any]) -> bool:
        return any(key in schema for key in ("const", "example", "default")) or bool(
            schema.get("examples") or schema.get("enum")
        )

    @staticmethod
    def _is_null_schema(schema: dict[str, Any]) -> bool:
        kind = schema.get("type")
        return kind == "null" or (isinstance(kind, list) and set(kind) == {"null"})

    @staticmethod
    def _allows_null_type(schema: dict[str, Any]) -> bool:
        kind = schema.get("type")
        return isinstance(kind, list) and "null" in kind

    def _kind(self, schema: dict[str, Any], location: str) -> str | None:
        kind = schema.get("type")
        if isinstance(kind, list):
            non_null = [item for item in kind if item != "null"]
            if len(non_null) == 1:
                return non_null[0]
            if not non_null:
                return "null"
            raise UnsupportedSchemaError(f"ambiguous type array at {location}: {kind!r}")
        if kind is not None and not isinstance(kind, str):
            raise UnsupportedSchemaError(f"invalid schema type at {location}")
        return kind

    def _coerce_context(self, schema: dict[str, Any], value: Any, location: str) -> Any:
        schema = self._normalize_schema(schema, location)
        if "oneOf" in schema or "anyOf" in schema:
            return self._coerce_context(
                self._select_composed(schema, {location.rsplit('.', 1)[-1]: value}, location),
                value,
                location,
            )
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            desired_values = [value]
            if isinstance(value, bool):
                desired_values.extend(["active" if value else "inactive", "enabled" if value else "disabled"])
            for desired in desired_values:
                for candidate in schema["enum"]:
                    if str(candidate).lower() == str(desired).lower():
                        return self._exact(candidate)
            raise PayloadSynthesisError(
                f"context value {value!r} is not allowed by enum at {location}"
            )
        kind = self._kind(schema, location)
        try:
            if kind == "integer":
                number = Decimal(str(value))
                if number != number.to_integral_value():
                    raise PayloadSynthesisError(
                        f"non-integral context value {value!r} at {location}"
                    )
                return int(number)
            if kind == "number":
                return Decimal(str(value))
            if kind == "boolean":
                if isinstance(value, bool):
                    return value
                normalized = str(value).lower()
                if normalized in {"1", "true", "yes", "active", "enabled"}:
                    return True
                if normalized in {"0", "false", "no", "inactive", "disabled"}:
                    return False
                raise PayloadSynthesisError(f"invalid boolean context value at {location}")
        except InvalidOperation as exc:
            raise PayloadSynthesisError(f"invalid numeric context value at {location}") from exc
        return self._exact(value)

    def _context_value(self, name: str, context: dict[str, Any]) -> Any:
        normalized = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower().replace("-", "_")
        aliases = {
            "vendor_id": {"vendor_id", "vendor", "supplier_id"},
            "po_id": {"po_id", "purchase_order_id", "purchase_order"},
            "invoice_id": {"invoice_id"},
            "line_id": {"line_id", "po_line_id", "purchase_order_line_id", "item_line_id"},
            "invoice_number": {"invoice_number", "invoice_no", "number"},
            "sku": {"sku", "item_code", "product_code", "material_code", "item_id", "product_id"},
            "quantity": {
                "quantity",
                "qty",
                "qty_ordered",
                "qty_received",
                "ordered_quantity",
                "received_quantity",
                "quantity_received",
            },
            "unit_price": {"unit_price", "price", "agreed_unit_price", "unit_cost"},
            "amount": {
                "amount",
                "total",
                "total_amount",
                "invoice_amount",
                "invoice_value",
                "gross_amount",
            },
            "name": {"name", "vendor_name", "supplier_name"},
            "code": {"code", "vendor_code", "supplier_code"},
            "status": {"status", "vendor_status"},
            "active": {"active", "is_active", "enabled", "active_status"},
            "email": {"email", "contact_email"},
            "description": {"description", "memo", "note", "notes"},
        }
        for canonical, names in aliases.items():
            if normalized in names and canonical in context:
                return context[canonical]
        if normalized in {"status", "vendor_status", "active_status"} and "active" in context:
            return "active" if bool(context["active"]) else "inactive"
        return context.get(normalized)

    def _enum(self, values: list[Any], name: str, context: dict[str, Any]) -> Any:
        contextual = self._context_value(name.rsplit(".", 1)[-1], context)
        if contextual is not None:
            return self._coerce_context({"enum": values}, contextual, name)
        return self._exact(copy.deepcopy(values[0]))

    @classmethod
    def _exact(cls, value: Any) -> Any:
        if isinstance(value, float):
            return Decimal(str(value))
        if isinstance(value, dict):
            return {key: cls._exact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [cls._exact(item) for item in value]
        return value
