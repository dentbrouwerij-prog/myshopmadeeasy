# shopify_client.py
from __future__ import annotations

import json
import random
import time
from pathlib import Path
import requests
from typing import Dict, List, Any, Iterable, Optional


class ShopifyClient:
    def __init__(self, shop_url: str, admin_token: str, api_version: str) -> None:
        self.shop_url = shop_url
        self.admin_token = admin_token
        self.api_version = api_version
        self.endpoint = f"https://{shop_url}/admin/api/{api_version}/graphql.json"

        self._headers = {
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": self.admin_token,
        }
        self._cached_shop_identity: Dict[str, str] | None = None
        self._cached_shop_identity_checked_at: float | None = None
        self._shop_binding_mismatch_error: str | None = None
        self._expected_shop_domain: str = ""

    # ---------- low level ----------

    @staticmethod
    def _ensure_product_gid(gid: str) -> str:
        out = str(gid or "").strip()
        if not out or not out.startswith("gid://shopify/Product/"):
            raise RuntimeError(
                "Invalid Shopify product ID. Expected format: gid://shopify/Product/..."
            )
        return out

    @staticmethod
    def _shopify_search_quote(value: str) -> str:
        s = str(value or "").strip()
        if not s:
            return '""'
        s = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{s}"'

    @staticmethod
    def _graphql_string_literal(value: str) -> str:
        return json.dumps(str(value or ""))


    def _post(self, query: str, variables: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Robust GraphQL POST with retry/backoff.
        Retries on:
          - 429 (rate limit)
          - 5xx (transient Shopify errors)
          - network timeouts / connection errors
        """
        max_attempts = 8
        base_sleep = 1.0

        payload = {"query": query, "variables": variables or {}}

        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                resp = requests.post(
                    self.endpoint,
                    json=payload,
                    headers=self._headers,
                    timeout=60,
                )

                # Rate limit
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    last_exc = RuntimeError(
                        f"HTTP 429 Throttled (Retry-After={retry_after or 'n/a'})"
                    )
                    if retry_after and retry_after.isdigit():
                        sleep_s = float(retry_after)
                    else:
                        # exponential backoff + jitter
                        sleep_s = min(60.0, base_sleep * (2 ** (attempt - 1))) + random.uniform(0, 0.5)
                    time.sleep(sleep_s)
                    continue

                # Transient server errors
                if 500 <= resp.status_code <= 599:
                    last_exc = RuntimeError(
                        f"HTTP {resp.status_code} from Shopify GraphQL endpoint"
                    )
                    sleep_s = min(60.0, base_sleep * (2 ** (attempt - 1))) + random.uniform(0, 0.5)
                    time.sleep(sleep_s)
                    continue

                resp.raise_for_status()

                data = resp.json()

                # Shopify can return top-level errors even with 200
                if isinstance(data, dict) and "errors" in data and data["errors"]:
                    errors = data["errors"]
                    first_line = ""
                    try:
                        if isinstance(errors, list) and errors:
                            first = errors[0]
                            if isinstance(first, dict):
                                first_line = str(first.get("message") or "").strip()
                            else:
                                first_line = str(first).strip()
                    except Exception:
                        first_line = ""
                    errors_json = json.dumps(errors, ensure_ascii=False)
                    raise RuntimeError(
                        f"Shopify GraphQL errors: {first_line or 'see full errors'} | full={errors_json!r}"
                    )

                if not isinstance(data, dict) or "data" not in data:
                    raise RuntimeError(f"Unexpected Shopify GraphQL response: {data}")

                return data["data"]

            except (requests.Timeout, requests.ConnectionError) as e:
                last_exc = e
                sleep_s = min(60.0, base_sleep * (2 ** (attempt - 1))) + random.uniform(0, 0.5)
                time.sleep(sleep_s)
                continue
            except Exception as e:
                last_exc = e
                # Do not blindly retry unknown exceptions too long
                if attempt >= max_attempts:
                    break
                sleep_s = min(30.0, base_sleep * (2 ** (attempt - 1))) + random.uniform(0, 0.5)
                time.sleep(sleep_s)

        raise RuntimeError(f"GraphQL POST failed after retries: {last_exc}")

    @staticmethod
    def _normalize_domain(value: str) -> str:
        s = str(value or "").strip().lower()
        if s.startswith("https://"):
            s = s[8:]
        elif s.startswith("http://"):
            s = s[7:]
        s = s.strip().strip("/")
        return s

    def bind_expected_shop_domain(self, expected_shop_domain: str) -> None:
        self._expected_shop_domain = str(expected_shop_domain or "").strip()

    def _assert_write_shop_binding(self) -> None:
        expected = str(self._expected_shop_domain or "").strip()
        self.assert_bound_to_shop(expected)

    def get_shop_identity(self) -> Dict[str, str]:
        if self._cached_shop_identity is not None:
            return dict(self._cached_shop_identity)

        query = """
        query {
          shop {
            id
            primaryDomain { host }
            myshopifyDomain
            name
          }
        }
        """
        try:
            data = self._post(query, {})
        except Exception as e:
            raise RuntimeError(f"Failed to fetch shop identity: {e}") from e

        shop = (data or {}).get("shop") if isinstance(data, dict) else None
        if not isinstance(shop, dict):
            raise RuntimeError("Failed to fetch shop identity: missing `shop` in response.")

        shop_gid = str(shop.get("id") or "").strip()
        myshopify_domain = str(shop.get("myshopifyDomain") or "").strip()
        name = str(shop.get("name") or "").strip()
        primary_domain = str(
            ((shop.get("primaryDomain") or {}).get("host") if isinstance(shop.get("primaryDomain"), dict) else "")
            or ""
        ).strip()
        if not myshopify_domain:
            raise RuntimeError(
                "Failed to fetch shop identity: response did not include `myshopifyDomain`."
            )

        out = {
            "shop_gid": shop_gid,
            "myshopify_domain": myshopify_domain,
            "primary_domain": primary_domain,
            "name": name,
        }
        self._cached_shop_identity = dict(out)
        self._cached_shop_identity_checked_at = time.time()
        return out

    def assert_bound_to_shop(self, expected_shop_domain: str) -> None:
        if self._shop_binding_mismatch_error:
            raise RuntimeError(self._shop_binding_mismatch_error)

        expected = self._normalize_domain(str(expected_shop_domain or ""))
        if not expected:
            raise RuntimeError("Shop binding is missing in this database.")

        identity = self.get_shop_identity()
        token_shop = self._normalize_domain(str(identity.get("myshopify_domain") or ""))
        primary_shop = self._normalize_domain(str(identity.get("primary_domain") or ""))

        match_ok = False
        if ".myshopify.com" in expected:
            match_ok = bool(token_shop and token_shop == expected)
        else:
            match_ok = bool(
                (primary_shop and primary_shop == expected)
                or (token_shop and token_shop == expected)
            )

        if match_ok:
            return

        token_display = token_shop or primary_shop or "(unknown shop)"
        msg = (
            f"Shop mismatch: This token belongs to '{token_display}' but this database is bound to '{expected}'. "
            "To prevent cross-store writes, the operation was blocked. "
            "Open Settings -> Shopify credentials and fix the domain/token, or create a new database for the other store."
        )
        self._shop_binding_mismatch_error = msg
        raise RuntimeError(msg)

    def _get_current_bulk_operation(self) -> Dict[str, Any]:
        query = """
        query CurrentBulk {
          currentBulkOperation {
            id
            status
            errorCode
            createdAt
            completedAt
            objectCount
            fileSize
            url
            partialDataUrl
          }
        }
        """
        data = self._post(query, {})
        op = data.get("currentBulkOperation")
        return op or {}

    def _run_bulk_query(self, bulk_query: str) -> str:
        """
        Start a bulk operation. Shopify allows only one bulk operation at a time per shop.
        Returns bulk operation GID.
        """
        mutation = """
        mutation RunBulk($query: String!) {
          bulkOperationRunQuery(query: $query) {
            bulkOperation { id status }
            userErrors { field message }
          }
        }
        """
        data = self._post(mutation, {"query": bulk_query})
        res = data.get("bulkOperationRunQuery") or {}
        errs = res.get("userErrors") or []
        if errs:
            compact = "; ".join(
                f"{e.get('field')}: {e.get('message')}" for e in errs
            )
            errs_json = json.dumps(errs, ensure_ascii=False)
            raise RuntimeError(
                f"bulkOperationRunQuery errors: {compact} | full_userErrors={errs_json!r}"
            )
        op = res.get("bulkOperation") or {}
        gid = op.get("id")
        if not gid:
            raise RuntimeError("bulkOperationRunQuery returned no id")
        return str(gid)

    def _poll_bulk_until_done(
            self,
            *,
            expect_id: str | None = None,
            poll_seconds: float = 2.5,
            timeout_seconds: float = 60 * 45,
    ) -> Dict[str, Any]:
        """
        Poll currentBulkOperation until terminal status.
        Terminal: COMPLETED / FAILED / CANCELED
        If expect_id is provided, we wait until currentBulkOperation.id matches.
        """
        t0 = time.time()
        last_status = None

        while True:
            op = self._get_current_bulk_operation()
            if not op:
                time.sleep(poll_seconds)
                if time.time() - t0 > timeout_seconds:
                    raise RuntimeError("Bulk poll timeout (no currentBulkOperation)")
                continue

            op_id = str(op.get("id") or "")
            status = str(op.get("status") or "")

            if expect_id and op_id and op_id != expect_id:
                # Another bulk op is running; wait.
                time.sleep(poll_seconds)
                if time.time() - t0 > timeout_seconds:
                    raise RuntimeError(
                        f"Bulk poll timeout (waiting for id={expect_id}, current={op_id}, status={status})")
                continue

            if status != last_status:
                last_status = status  # useful for debugging/logging if you later want it

            if status in {"COMPLETED", "FAILED", "CANCELED"}:
                return op

            time.sleep(poll_seconds)
            if time.time() - t0 > timeout_seconds:
                raise RuntimeError(f"Bulk poll timeout (status={status})")

    def _ensure_no_running_bulk(self, *, timeout_seconds: float = 60 * 10) -> None:
        """
        Shopify allows only one running bulk operation at a time.
        If one is running, wait until it finishes (or timeout).
        """
        t0 = time.time()
        while True:
            op = self._get_current_bulk_operation()
            if not op:
                return
            status = str(op.get("status") or "")
            if status in {"RUNNING", "CREATED"}:
                if time.time() - t0 > timeout_seconds:
                    raise RuntimeError("Another bulk operation is still running; timeout waiting.")
                time.sleep(2.5)
                continue
            return

    def run_bulk_products_index(self, *, query_filter: str | None = None) -> Dict[str, Any]:
        """
        Bulk export: Products + Metafields + Variants + Media.
        Returns the terminal currentBulkOperation dict (url on COMPLETED).
        """
        # Ensure we don't collide with another bulk job
        self._ensure_no_running_bulk()
        products_args = ""
        filter_text = str(query_filter or "").strip()
        if filter_text:
            products_args = (
                f"(query: {self._graphql_string_literal(filter_text)}, sortKey: UPDATED_AT)"
            )
        products_root = f"products{products_args}"

        bulk_query_with_variant_image = '''
        {
          ''' + products_root + ''' {
            edges {
              node {
                __typename
                id
                handle
                title
                vendor
                productType
                status
                tags
                descriptionHtml
                description
                createdAt
                publishedAt
                updatedAt
                totalInventory
                onlineStoreUrl
                onlineStorePreviewUrl
                templateSuffix
                seo { title description }

                # ✅ membership: collections per product (geen truncatie voor >250 collections totaal)
                collections(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      title
                      handle
                      updatedAt
                    }
                  }
                }

                productCategory {
                  productTaxonomyNode { id fullName name }
                }

                priceRangeV2 {
                  minVariantPrice { amount currencyCode }
                  maxVariantPrice { amount currencyCode }
                }

                options {
                  id
                  name
                  position
                  values
                }

                featuredMedia {
                  __typename
                  ... on MediaImage {
                    id
                    alt
                    image { url altText width height }
                  }
                }

                metafields(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      namespace
                      key
                      type
                      value
                    }
                  }
                }

                variants(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      createdAt
                      updatedAt
                      title
                      position
                      sku
                      barcode
                      price
                      compareAtPrice
                      image {
                        url
                      }
                      inventoryPolicy
                      availableForSale
                      taxable
                      inventoryQuantity
                      inventoryItem {
                        id
                        tracked
                        requiresShipping
                        measurement { weight { value unit } }
                      }
                      selectedOptions { name value }
                    }
                  }
                }

                media(first: 250) {
                  edges {
                    node {
                      __typename
                      ... on MediaImage {
                        id
                        alt
                        image { url altText width height }
                      }
                      ... on Video {
                        id
                        alt
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                        sources { url mimeType }
                      }
                      ... on ExternalVideo {
                        id
                        alt
                        embeddedUrl
                        host
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                      }
                      ... on Model3d {
                        id
                        alt
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                        sources { url mimeType }
                      }
                    }
                  }
                }
              }
            }
          }
        }
        '''

        bulk_query_no_variant_image = '''
        {
          ''' + products_root + ''' {
            edges {
              node {
                __typename
                id
                handle
                title
                vendor
                productType
                status
                tags
                descriptionHtml
                description
                createdAt
                publishedAt
                updatedAt
                totalInventory
                onlineStoreUrl
                onlineStorePreviewUrl
                templateSuffix
                seo { title description }

                # ✅ membership: collections per product (geen truncatie voor >250 collections totaal)
                collections(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      title
                      handle
                      updatedAt
                    }
                  }
                }

                productCategory {
                  productTaxonomyNode { id fullName name }
                }

                priceRangeV2 {
                  minVariantPrice { amount currencyCode }
                  maxVariantPrice { amount currencyCode }
                }

                options {
                  id
                  name
                  position
                  values
                }

                featuredMedia {
                  __typename
                  ... on MediaImage {
                    id
                    alt
                    image { url altText width height }
                  }
                }

                metafields(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      namespace
                      key
                      type
                      value
                    }
                  }
                }

                variants(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      createdAt
                      updatedAt
                      title
                      position
                      sku
                      barcode
                      price
                      compareAtPrice
                      inventoryPolicy
                      availableForSale
                      taxable
                      inventoryQuantity
                      inventoryItem {
                        id
                        tracked
                        requiresShipping
                        measurement { weight { value unit } }
                      }
                      selectedOptions { name value }
                    }
                  }
                }

                media(first: 250) {
                  edges {
                    node {
                      __typename
                      ... on MediaImage {
                        id
                        alt
                        image { url altText width height }
                      }
                      ... on Video {
                        id
                        alt
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                        sources { url mimeType }
                      }
                      ... on ExternalVideo {
                        id
                        alt
                        embeddedUrl
                        host
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                      }
                      ... on Model3d {
                        id
                        alt
                        preview {
                          ... on MediaPreviewImage {
                            image { url altText width height }
                          }
                        }
                        sources { url mimeType }
                      }
                    }
                  }
                }
              }
            }
          }
        }
        '''

        try:
            op_id = self._run_bulk_query(bulk_query_with_variant_image)
        except RuntimeError as e:
            msg = str(e).lower()
            if "image" in msg and "variant" in msg:
                op_id = self._run_bulk_query(bulk_query_no_variant_image)
            else:
                raise
        op = self._poll_bulk_until_done(expect_id=op_id)

        status = str(op.get("status") or "")
        if status != "COMPLETED":
            raise RuntimeError(f"Products bulk failed: status={status} errorCode={op.get('errorCode')}")

        object_count_raw = str(op.get("objectCount") or "").strip()
        object_count = int(object_count_raw) if object_count_raw.isdigit() else None
        if not op.get("url") and object_count != 0:
            raise RuntimeError("Products bulk completed but URL missing")

        return op

    def run_bulk_variants_media_index(self) -> Dict[str, Any]:
        """
        Bulk export: Variant -> Media links.
        Returns the terminal currentBulkOperation dict (url on COMPLETED).
        """
        self._ensure_no_running_bulk()

        bulk_query = r'''
        {
          productVariants(first: 250) {
            edges {
              node {
                __typename
                id
                product { id }
                media(first: 50) {
                  edges {
                    node { __typename id }
                  }
                }
              }
            }
          }
        }
        '''

        op_id = self._run_bulk_query(bulk_query)
        op = self._poll_bulk_until_done(expect_id=op_id)

        status = str(op.get("status") or "")
        if status != "COMPLETED":
            raise RuntimeError(f"Variants media bulk failed: status={status} errorCode={op.get('errorCode')}")

        if not op.get("url"):
            raise RuntimeError("Variants media bulk completed but URL missing")

        return op

    def run_bulk_collections_metadata_index(self) -> Dict[str, Any]:
        """Bulk export: Collections metadata (full).

        This is Option B: a dedicated collections bulk query that yields Collection rows
        without __parentId. Use this together with the products bulk (which yields membership
        Collection rows with __parentId) to have both metadata and membership.

        Returns the terminal currentBulkOperation dict (url on COMPLETED).
        """
        self._ensure_no_running_bulk()

        bulk_query = r'''
        {
          collections {
            edges {
              node {
                __typename
                id
                title
                handle
                descriptionHtml
                sortOrder
                updatedAt

                productsCount {
                  count
                }

                image {
                  url
                  altText
                  width
                  height
                }

                ruleSet {
                  appliedDisjunctively
                  rules {
                    column
                    relation
                    condition
                    conditionObject {
                      __typename
                      ... on CollectionRuleCategoryCondition {
                        value {
                          ... on TaxonomyCategory {
                            id
                            name
                            fullName
                          }
                        }
                      }
                      ... on CollectionRuleMetafieldCondition {
                        metafieldDefinition {
                          id
                          namespace
                          key
                          name
                          ownerType
                          useAsCollectionCondition
                          type { name }
                        }
                      }
                    }
                  }
                }

                metafields(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      namespace
                      key
                      type
                      value
                    }
                  }
                }
              }
            }
          }
        }
        '''

        op_id = self._run_bulk_query(bulk_query)
        op = self._poll_bulk_until_done(expect_id=op_id)

        status = str(op.get("status") or "")
        if status != "COMPLETED":
            raise RuntimeError(f"Collections metadata bulk failed: status={status} errorCode={op.get('errorCode')}")

        if not op.get("url"):
            raise RuntimeError("Collections metadata bulk completed but URL missing")

        return op

    def run_bulk_collections_index(self) -> Dict[str, Any]:
        """
        Bulk export collection membership via Product -> collections.
        This avoids the 250-products-per-collection truncation problem.

        Output will contain:
          - Product rows (__typename=Product)
          - Collection rows (__typename=Collection) with __parentId = Product.id
        """
        self._ensure_no_running_bulk()

        bulk_query = r'''
        {
          products {
            edges {
              node {
                __typename
                id
                title
                handle
                vendor
                productType
                status

                collections(first: 250) {
                  edges {
                    node {
                      __typename
                      id
                      title
                      handle
                      updatedAt
                    }
                  }
                }
              }
            }
          }
        }
        '''

        op_id = self._run_bulk_query(bulk_query)
        op = self._poll_bulk_until_done(expect_id=op_id)

        status = str(op.get("status") or "")
        if status != "COMPLETED":
            raise RuntimeError(f"Collections bulk failed: status={status} errorCode={op.get('errorCode')}")

        if not op.get("url"):
            raise RuntimeError("Collections bulk completed but URL missing")

        return op

    # ---------- high level ----------
    def iter_all_products(self) -> Iterable[Dict[str, Any]]:
        """
        Leest ALLE producten in pagina's van 250 (Shopify-max).
        Loopt door tot pageInfo.hasNextPage = False.
        """
        query = """
        query GetProducts($cursor: String) {
          products(first: 250, after: $cursor) {
            edges {
              cursor
              node {
                id
                title
                handle
                status
                descriptionHtml
                vendor
                productType
                tags
                createdAt
                publishedAt
                description
                onlineStoreUrl
                onlineStorePreviewUrl
                totalInventory
                seo {
                  title
                  description
                }
                templateSuffix
                priceRangeV2 {
                  minVariantPrice { amount currencyCode }
                  maxVariantPrice { amount currencyCode }
                }
                featuredMedia {
                  __typename
                  alt
                  preview {
                    image { url altText }
                  }
                }
              }
            }
            pageInfo {
              hasNextPage
              endCursor
            }
          }
        }
        """

        cursor = None
        page = 1
        total = 0

        while True:
            data = self._post(query, {"cursor": cursor})
            products_conn = data["products"]
            edges = products_conn["edges"]

            # Debug: hoeveel per pagina?
            print(f"[Shopify] Page {page}: {len(edges)} producten, cursor={cursor!r}")

            if not edges:
                # Geen producten (meer)
                break

            for edge in edges:
                node = edge["node"]
                total += 1
                yield node

            page_info = products_conn["pageInfo"]
            if not page_info["hasNextPage"]:
                print(f"[Shopify] Geen volgende pagina meer na page {page}, totaal {total}")
                break

            cursor = page_info["endCursor"]
            page += 1

    def fetch_product_nested_page(
        self,
        product_gid: str,
        *,
        variants_cursor: Optional[str] = None,
        images_cursor: Optional[str] = None,
        metafields_cursor: Optional[str] = None,
        page_size: int = 100,
    ) -> Dict[str, Any]:
        """Fetch one page of nested data (variants/images/metafields/options) for a single product."""
        query = """
        query ProductNested(
          $id: ID!,
          $vcur: String,
          $icur: String,
          $mcur: String,
          $n: Int!
        ) {
          product(id: $id) {
            id
            title
            handle
            status
            descriptionHtml
            vendor
            productType
            tags
            createdAt
            updatedAt
            publishedAt
            description
            onlineStoreUrl
            onlineStorePreviewUrl
            totalInventory
            seo {
              title
              description
            }
            templateSuffix
            priceRangeV2 {
              minVariantPrice { amount currencyCode }
              maxVariantPrice { amount currencyCode }
            }
            featuredMedia {
              __typename
              alt
              preview { image { url altText } }
            }
            productCategory {
              productTaxonomyNode {
                id
                fullName
                name
              }
            }
            
            media(first: 50) {
              edges {
                node {
                  __typename
                  ... on MediaImage {
                    id
                    alt
                    image {
                      url
                      altText
                    }
                  }
                  ... on Video {
                    id
                    alt
                    sources {
                      url
                      mimeType
                    }
                  }
                  ... on ExternalVideo {
                    id
                    alt
                    embeddedUrl
                    host
                  }
                  ... on Model3d {
                    id
                    alt
                    sources {
                      url
                      mimeType
                    }
                  }
                }
              }
            }

            options {
              name
              position
              values
            }

            variants(first: $n, after: $vcur) {
              edges {
                cursor
                node {
                  id
                  title
                  sku
                  barcode
                  price
                  compareAtPrice
                  selectedOptions { name value }
                  inventoryQuantity
                }
              }
              pageInfo { hasNextPage endCursor }
            }

            images(first: $n, after: $icur) {
              edges {
                cursor
                node {
                  id
                  url
                  altText
                }
              }
              pageInfo { hasNextPage endCursor }
            }

            metafields(first: $n, after: $mcur) {
              edges {
                cursor
                node {
                  id
                  namespace
                  key
                  type
                  value
                }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """

        data = self._post(
            query,
            {
                "id": product_gid,
                "vcur": variants_cursor,
                "icur": images_cursor,
                "mcur": metafields_cursor,
                "n": int(page_size),
            },
        )

        prod = data.get("product")
        if not prod:
            raise RuntimeError(f"Product not found for gid={product_gid}")

        def _conn_info(conn: Dict[str, Any]) -> Dict[str, Any]:
            pi = conn.get("pageInfo") or {}
            return {
                "hasNextPage": bool(pi.get("hasNextPage")),
                "endCursor": pi.get("endCursor"),
                "count": len((conn.get("edges") or [])),
            }

        return {
            "product": prod,
            "pageInfo": {
                "variants": _conn_info(prod.get("variants") or {}),
                "images": _conn_info(prod.get("images") or {}),
                "metafields": _conn_info(prod.get("metafields") or {}),
            },
        }

    def get_product_basic(self, product_gid: str) -> Dict[str, Any] | None:
        gid = self._ensure_product_gid(product_gid)
        query = """
        query ProductBasic($id: ID!) {
          product(id: $id) {
            id
            handle
            title
            status
            createdAt
            updatedAt
          }
        }
        """
        data = self._post(query, {"id": gid})
        product = data.get("product") if isinstance(data, dict) else None
        return dict(product) if isinstance(product, dict) and product else None

    def find_product_by_handle(self, handle: str) -> Dict[str, Any] | None:
        handle_norm = str(handle or "").strip()
        if not handle_norm:
            return None
        query = """
        query ProductByHandle($query: String!) {
          products(first: 2, query: $query) {
            edges {
              node {
                id
                handle
                title
                status
                createdAt
                updatedAt
              }
            }
          }
        }
        """
        search_query = f"handle:{self._shopify_search_quote(handle_norm)}"
        data = self._post(query, {"query": search_query})
        edges = ((data or {}).get("products") or {}).get("edges") or []
        for edge in edges:
            node = (edge or {}).get("node") or {}
            if str(node.get("handle") or "").strip() == handle_norm:
                return dict(node)
        return None

    def search_product_categories(self, query_text: str, *, first: int = 25) -> List[Dict[str, Any]]:
        search_text = str(query_text or "").strip()
        if not search_text:
            return []
        query = """
        query SearchProductCategories($search: String!, $first: Int!) {
          taxonomy {
            categories(search: $search, first: $first) {
              edges {
                node {
                  id
                  name
                  fullName
                  isLeaf
                  isRoot
                }
              }
            }
          }
        }
        """
        data = self._post(query, {"search": search_text, "first": int(max(1, first))})
        edges = (((data or {}).get("taxonomy") or {}).get("categories") or {}).get("edges") or []
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for edge in edges:
            node = (edge or {}).get("node") or {}
            gid = str(node.get("id") or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            out.append(
                {
                    "id": gid,
                    "name": str(node.get("name") or "").strip(),
                    "full_name": str(node.get("fullName") or "").strip(),
                    "is_leaf": bool(node.get("isLeaf")),
                    "is_root": bool(node.get("isRoot")),
                }
            )
        return out

    def update_product(self, product_gid: str, row: Dict[str, Any], changed_columns: List[str]) -> None:
        """
        Stuurt alleen de velden terug die daadwerkelijk gewijzigd zijn.
        row is één db-record inclusief alle kolommen.
        """
        self._assert_write_shop_binding()
        self._ensure_product_gid(product_gid)
        input_payload = self.build_product_update_input(product_gid, row, changed_columns)

        # 4) Only now decide whether we actually have anything to send
        if len(input_payload) == 1:
            # alleen id, dus niets te doen
            return

        mutation = """
        mutation UpdateProduct($product: ProductUpdateInput!) {
          productUpdate(product: $product) {
            product { id title handle }
            userErrors { field message }
          }
        }
        """

        data = self._post(mutation, {"product": input_payload})
        result = data["productUpdate"]
        errors = result.get("userErrors") or []
        if errors:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors)
            raise RuntimeError(f"Shopify productUpdate errors for {product_gid}: {msg}")

    def build_product_update_input(
        self,
        product_gid: str,
        row: Dict[str, Any],
        changed_columns: List[str],
    ) -> Dict[str, Any]:
        """Build ProductInput payload from the same mapping used by update_product."""
        input_payload: Dict[str, Any] = {"id": str(product_gid)}

        col_map = {
            "title": "title",
            "body_html": "descriptionHtml",
            "vendor": "vendor",
            "product_type": "productType",
            "status": "status",
            "tags": "tags",
            "category": "category",
        }
        changed = [str(c) for c in (changed_columns or []) if str(c)]

        for col in changed:
            if col not in col_map:
                continue
            if col == "tags":
                tags_str = row.get("tags") or ""
                input_payload["tags"] = [t.strip() for t in str(tags_str).split(",") if t.strip()]
            elif col == "category":
                input_payload["category"] = row.get("category_gid") or None
            else:
                input_payload[col_map[col]] = row.get(col)

        seo_obj: Dict[str, Any] = {}
        if "seo_title" in changed:
            seo_obj["title"] = row.get("seo_title") or None
        if "seo_description" in changed:
            seo_obj["description"] = row.get("seo_description") or None
        if seo_obj:
            input_payload["seo"] = seo_obj

        if "template_suffix" in changed:
            input_payload["templateSuffix"] = row.get("template_suffix") or None

        return input_payload

    def build_product_create_input(self, row: Dict[str, Any]) -> Dict[str, Any]:
        input_payload: Dict[str, Any] = {}

        title = str(row.get("title") or "").strip()
        if title:
            input_payload["title"] = title

        body_html = row.get("body_html")
        if body_html is not None:
            input_payload["descriptionHtml"] = body_html

        vendor = row.get("vendor")
        if vendor is not None:
            input_payload["vendor"] = vendor

        product_type = row.get("product_type")
        if product_type is not None:
            input_payload["productType"] = product_type

        status = row.get("status")
        if status is not None:
            input_payload["status"] = status

        tags_str = str(row.get("tags") or "").strip()
        if tags_str:
            input_payload["tags"] = [t.strip() for t in tags_str.split(",") if t.strip()]

        seo_obj: Dict[str, Any] = {}
        if row.get("seo_title") is not None:
            seo_obj["title"] = row.get("seo_title") or None
        if row.get("seo_description") is not None:
            seo_obj["description"] = row.get("seo_description") or None
        if seo_obj:
            input_payload["seo"] = seo_obj

        if row.get("template_suffix") is not None:
            input_payload["templateSuffix"] = row.get("template_suffix") or None

        if "category_gid" in row or "category" in row:
            input_payload["category"] = row.get("category_gid") or None

        return input_payload

    def product_create(self, row: Dict[str, Any]) -> Dict[str, Any]:
        self._assert_write_shop_binding()
        product_input = self.build_product_create_input(row)

        mutation = """
        mutation CreateProduct($product: ProductCreateInput!) {
          productCreate(product: $product) {
            product {
              id
              handle
              title
              status
              createdAt
              updatedAt
            }
            userErrors { field message }
          }
        }
        """

        data = self._post(mutation, {"product": product_input})
        result = data.get("productCreate") or {}
        errors = result.get("userErrors") or []
        if errors:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors)
            raise RuntimeError(f"Shopify productCreate errors: {msg}")
        product = result.get("product") or {}
        gid = str(product.get("id") or "").strip()
        if not gid:
            raise RuntimeError("Shopify productCreate returned no product id")
        return product

    def product_delete(self, product_gid: str) -> Dict[str, Any]:
        self._assert_write_shop_binding()
        self._ensure_product_gid(product_gid)
        mutation = """
        mutation DeleteProduct($input: ProductDeleteInput!, $synchronous: Boolean!) {
          productDelete(input: $input, synchronous: $synchronous) {
            deletedProductId
            userErrors { field message }
          }
        }
        """
        data = self._post(
            mutation,
            {"input": {"id": product_gid}, "synchronous": True},
        )
        result = data.get("productDelete") or {}
        errors = result.get("userErrors") or []
        if errors:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errors)
            raise RuntimeError(f"Shopify productDelete errors: {msg}")
        deleted_id = str(result.get("deletedProductId") or "").strip()
        if deleted_id and deleted_id != product_gid:
            raise RuntimeError(
                f"Shopify productDelete returned unexpected deleted product id: {deleted_id}"
            )
        return result

    # ---------- additional high level writers/readers (for sync engine) ----------

    def metafields_set(self, inputs: List[Dict[str, Any]]) -> None:
        """Upsert metafields via metafieldsSet."""
        self._assert_write_shop_binding()
        mutation = """
        mutation SetMetafields($metafields: [MetafieldsSetInput!]!) {
          metafieldsSet(metafields: $metafields) {
            metafields { id namespace key type value }
            userErrors { field message }
          }
        }
        """
        data = self._post(mutation, {"metafields": inputs})
        res = data.get("metafieldsSet") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify metafieldsSet errors: {msg}")


    def product_variants_bulk_update(self, product_gid: str, variant_inputs: List[Dict[str, Any]]) -> None:
        """Bulk update variants on a product."""
        self._assert_write_shop_binding()
        mutation = """
        mutation BulkUpdateVariants($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
          productVariantsBulkUpdate(productId: $productId, variants: $variants) {
            product { id }
            productVariants { id sku barcode price compareAtPrice }
            userErrors { field message }
          }
        }
        """
        data = self._post(mutation, {"productId": product_gid, "variants": variant_inputs})
        res = data.get("productVariantsBulkUpdate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify productVariantsBulkUpdate errors: {msg}")


    def fetch_product_media_image_urls(self, product_gid: str) -> List[str]:
        """Return MediaImage.image.url for up to 250 media items."""
        query = """
        query ProductMedia($id: ID!) {
          product(id: $id) {
            media(first: 250) {
              edges {
                node {
                  ... on MediaImage {
                    image { url }
                  }
                }
              }
            }
          }
        }
        """
        data = self._post(query, {"id": product_gid})
        prod = (data.get("product") or {})
        media = (prod.get("media") or {})
        edges = media.get("edges") or []
        out: List[str] = []
        for e in edges:
            node = (e or {}).get("node") or {}
            img = node.get("image") or {}
            url = img.get("url")
            if url:
                out.append(str(url))
        return out


    def product_create_media(self, product_gid: str, images: List[Dict[str, Any]]) -> None:
        """Create media on a product via productCreateMedia.

        `images` should be a list of CreateMediaInput dicts.
        Example item: {"mediaContentType":"IMAGE","originalSource":"https://...","alt":None}
        """
        self._assert_write_shop_binding()
        mutation = """
        mutation CreateMedia($productId: ID!, $media: [CreateMediaInput!]!) {
          productCreateMedia(productId: $productId, media: $media) {
            media { __typename ... on MediaImage { id status } }
            mediaUserErrors { field message }
            product { id }
          }
        }
        """
        data = self._post(mutation, {"productId": product_gid, "media": images})
        res = data.get("productCreateMedia") or {}
        errs = res.get("mediaUserErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify productCreateMedia errors: {msg}")

    # ---------- collections (basic CRUD) ----------

    def list_collections(self, *, page_size: int = 250) -> List[Dict[str, Any]]:
        """Return a list of collections (basic fields)."""
        query = """
        query GetCollections($cursor: String, $n: Int!) {
          collections(first: $n, after: $cursor) {
            edges {
              cursor
              node {
                id
                handle
                title
                updatedAt
                descriptionHtml
                ruleSet {
                  appliedDisjunctively
                  rules {
                    column
                    relation
                    condition
                    conditionObject {
                      __typename
                      ... on CollectionRuleCategoryCondition {
                        value {
                          ... on TaxonomyCategory {
                            id
                            name
                            fullName
                          }
                        }
                      }
                      ... on CollectionRuleMetafieldCondition {
                        metafieldDefinition {
                          id
                          namespace
                          key
                          name
                          ownerType
                          useAsCollectionCondition
                          type { name }
                        }
                      }
                    }
                  }
                }
              }
            }
            pageInfo { hasNextPage endCursor }
          }
        }
        """

        out: List[Dict[str, Any]] = []
        cursor: Optional[str] = None

        while True:
            data = self._post(query, {"cursor": cursor, "n": int(page_size)})
            conn = data.get("collections") or {}
            edges = conn.get("edges") or []
            for e in edges:
                node = (e or {}).get("node") or {}
                if node:
                    out.append(node)

            pi = conn.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                break
            cursor = pi.get("endCursor")

        return out

    def list_collection_condition_metafield_definitions(
            self,
            *,
            owner_type: str,
            page_size: int = 100,
    ) -> List[Dict[str, Any]]:
        query = """
        query CollectionConditionMetafieldDefinitions($ownerType: MetafieldOwnerType!, $cursor: String, $n: Int!) {
          metafieldDefinitions(ownerType: $ownerType, first: $n, after: $cursor) {
            nodes {
              id
              namespace
              key
              name
              ownerType
              useAsCollectionCondition
              type { name }
            }
            pageInfo { hasNextPage endCursor }
          }
        }
        """
        out: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        owner_type_norm = str(owner_type or "").strip().upper()
        if not owner_type_norm:
            return out
        while True:
            data = self._post(query, {"ownerType": owner_type_norm, "cursor": cursor, "n": int(page_size)})
            root = data.get("metafieldDefinitions") or {}
            for node in (root.get("nodes") or []):
                if not isinstance(node, dict):
                    continue
                if not bool(node.get("useAsCollectionCondition")):
                    continue
                out.append(node)
            page = root.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        return out

    def resolve_collection_condition_metafield_definition(
            self,
            *,
            owner_type: str,
            namespace: str,
            key: str,
    ) -> Dict[str, Any]:
        namespace_norm = str(namespace or "").strip().lower()
        key_norm = str(key or "").strip()
        if not namespace_norm or not key_norm:
            return {}
        for item in self.list_collection_condition_metafield_definitions(owner_type=owner_type):
            if str(item.get("namespace") or "").strip().lower() != namespace_norm:
                continue
            if str(item.get("key") or "").strip() != key_norm:
                continue
            return item
        return {}

    def create_collection(
            self,
            *,
            title: str,
            handle: Optional[str] = None,
            description_html: str = "",
            rule_set: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Create a collection; returns the new collection GID."""
        self._assert_write_shop_binding()
        mutation = """
        mutation CollectionCreate($input: CollectionInput!) {
          collectionCreate(input: $input) {
            collection { id handle title }
            userErrors { field message }
          }
        }
        """

        input_payload: Dict[str, Any] = {"title": title}

        if handle:
            input_payload["handle"] = handle

        if description_html:
            input_payload["descriptionHtml"] = description_html

        # SMART collections: ruleSet
        if rule_set is not None:
            input_payload["ruleSet"] = rule_set

        data = self._post(mutation, {"input": input_payload})
        res = data.get("collectionCreate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify collectionCreate errors: {msg}")

        col = res.get("collection") or {}
        gid = col.get("id")
        if not gid:
            raise RuntimeError("Shopify collectionCreate returned no id")
        return str(gid)

    def update_collection(
            self,
            collection_gid: str,
            *,
            title: Optional[str] = None,
            handle: Optional[str] = None,
            description_html: Optional[str] = None,
            sort_order: Optional[str] = None,
            rule_set: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Update a collection."""
        self._assert_write_shop_binding()
        self._ensure_collection_gid(collection_gid)
        mutation = """
        mutation CollectionUpdate($input: CollectionInput!) {
          collectionUpdate(input: $input) {
            collection { id handle title }
            userErrors { field message }
          }
        }
        """

        input_payload: Dict[str, Any] = {"id": collection_gid}

        if title is not None:
            input_payload["title"] = title

        if handle is not None:
            input_payload["handle"] = handle

        if description_html is not None:
            input_payload["descriptionHtml"] = description_html

        if sort_order is not None:
            input_payload["sortOrder"] = sort_order

        # IMPORTANT:
        # - SMART => pass ruleSet dict
        # - MANUAL => pass rule_set=None and DO NOT include ruleSet key at all
        #   (so Shopify keeps/clears depending on its behavior; in our dialog we will omit for manual)
        if rule_set is not None:
            input_payload["ruleSet"] = rule_set

        data = self._post(mutation, {"input": input_payload})
        res = data.get("collectionUpdate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify collectionUpdate errors: {msg}")

    def _ensure_collection_gid(self, gid: str) -> str:
        out = str(gid or "").strip()
        if not out or not out.startswith("gid://shopify/Collection/"):
            raise RuntimeError(
                "Invalid Shopify collection ID. Expected format: gid://shopify/Collection/..."
            )
        return out

    def upload_file_to_shopify(
        self,
        *,
        file_path: str,
        mime_type: str | None = None,
    ) -> Dict[str, Any]:
        self._assert_write_shop_binding()
        path = Path(str(file_path or "")).expanduser()
        if not path.exists() or not path.is_file():
            raise RuntimeError(f"File does not exist: {path}")

        suffix = str(path.suffix or "").strip().lower()
        mime = str(mime_type or "").strip().lower()
        if not mime:
            if suffix == ".png":
                mime = "image/png"
            elif suffix in {".jpg", ".jpeg"}:
                mime = "image/jpeg"
            elif suffix == ".webp":
                mime = "image/webp"
            else:
                mime = "application/octet-stream"

        file_size = int(path.stat().st_size or 0)
        file_name = str(path.name or "").strip()
        if not file_name:
            raise RuntimeError("Could not determine file name.")

        staged_mutation = """
        mutation StagedUploadsCreate($input: [StagedUploadInput!]!) {
          stagedUploadsCreate(input: $input) {
            stagedTargets {
              url
              resourceUrl
              parameters { name value }
            }
            userErrors { field message }
          }
        }
        """
        staged_input = {
            "input": [
                {
                    "resource": "FILE",
                    "filename": file_name,
                    "mimeType": mime,
                    "fileSize": str(file_size),
                    "httpMethod": "POST",
                }
            ]
        }
        staged_data = self._post(staged_mutation, staged_input)
        staged_res = staged_data.get("stagedUploadsCreate") or {}
        staged_errs = staged_res.get("userErrors") or []
        if staged_errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in staged_errs)
            raise RuntimeError(f"stagedUploadsCreate errors: {msg}")

        targets = staged_res.get("stagedTargets") or []
        if not targets:
            raise RuntimeError("stagedUploadsCreate returned no staged target.")
        target = targets[0] or {}
        upload_url = str(target.get("url") or "").strip()
        resource_url = str(target.get("resourceUrl") or "").strip()
        params = list(target.get("parameters") or [])
        if not upload_url or not resource_url:
            raise RuntimeError("stagedUploadsCreate returned an incomplete staged target.")

        form = {
            str(p.get("name") or ""): str(p.get("value") or "")
            for p in params
            if str(p.get("name") or "").strip()
        }
        try:
            with path.open("rb") as fh:
                files = {"file": (file_name, fh, mime)}
                resp = requests.post(upload_url, data=form, files=files, timeout=180)
        except Exception as e:
            raise RuntimeError(f"Staged upload failed: {e}") from e
        if not (200 <= int(resp.status_code) < 300):
            raise RuntimeError(f"Staged upload failed with HTTP {int(resp.status_code)}.")

        file_create_mutation = """
        mutation FileCreate($files: [FileCreateInput!]!) {
          fileCreate(files: $files) {
            files {
              id
              ... on MediaImage {
                image { url }
              }
              ... on GenericFile {
                url
              }
            }
            userErrors { field message }
          }
        }
        """
        file_create_data = self._post(
            file_create_mutation,
            {
                "files": [
                    {
                        "originalSource": resource_url,
                        "contentType": "IMAGE",
                    }
                ]
            },
        )
        file_create_res = file_create_data.get("fileCreate") or {}
        file_create_errs = file_create_res.get("userErrors") or []
        if file_create_errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in file_create_errs)
            raise RuntimeError(f"fileCreate errors: {msg}")
        files_out = file_create_res.get("files") or []
        if not files_out:
            raise RuntimeError("fileCreate returned no files.")

        first = files_out[0] or {}
        file_gid = str(first.get("id") or "").strip()
        if not file_gid:
            raise RuntimeError("fileCreate returned a file without id.")

        url = ""
        img = first.get("image")
        if isinstance(img, dict):
            url = str(img.get("url") or "").strip()
        if not url:
            url = str(first.get("url") or "").strip()
        if not url:
            url = str(self.get_file_image_url(file_gid) or "").strip()
        return {"file_gid": file_gid, "url": url}

    def upload_file_to_shopify_files(
        self,
        *,
        file_path: str,
        content_type: str | None = None,
    ) -> str:
        # Backward-compatible wrapper.
        out = self.upload_file_to_shopify(file_path=file_path, mime_type=content_type)
        gid = str(out.get("file_gid") or "").strip()
        if not gid:
            raise RuntimeError("upload_file_to_shopify returned no file_gid.")
        return gid

    def get_file_image_url(self, file_gid: str) -> str | None:
        gid = str(file_gid or "").strip()
        if not gid:
            return None
        query = """
        query GetFileImageUrl($id: ID!) {
          node(id: $id) {
            ... on MediaImage {
              image { url }
            }
            ... on GenericFile {
              url
            }
          }
        }
        """
        data = self._post(query, {"id": gid})
        node = data.get("node") if isinstance(data, dict) else None
        if not isinstance(node, dict):
            return None
        img = node.get("image")
        if isinstance(img, dict):
            url = str(img.get("url") or "").strip()
            if url:
                return url
        generic_url = str(node.get("url") or "").strip()
        return generic_url or None

    def update_collection_image(
        self,
        *,
        collection_gid: str,
        image_file_gid: str | None = None,
        image_src_url: str | None = None,
    ) -> Dict[str, Any]:
        self._assert_write_shop_binding()
        gid = self._ensure_collection_gid(collection_gid)
        src_url = str(image_src_url or "").strip()
        file_gid = str(image_file_gid or "").strip()
        if not src_url and not file_gid:
            raise RuntimeError("Provide either image_file_gid or image_src_url.")

        if not src_url:
            for _ in range(6):
                src_url = str(self.get_file_image_url(file_gid) or "").strip()
                if src_url:
                    break
                time.sleep(1.0)
            if not src_url:
                raise RuntimeError("Could not resolve image URL for uploaded file.")

        image_input: Any = {"src": src_url}

        mutation = """
        mutation CollectionUpdateImage($input: CollectionInput!) {
          collectionUpdate(input: $input) {
            collection {
              id
              title
              updatedAt
              image { url altText }
            }
            userErrors { field message }
          }
        }
        """
        data = self._post(
            mutation,
            {
                "input": {
                    "id": gid,
                    "image": image_input,
                }
            },
        )
        res = data.get("collectionUpdate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify collectionUpdate errors: {msg}")
        collection = res.get("collection")
        if not isinstance(collection, dict):
            raise RuntimeError("Shopify collectionUpdate did not return collection.")
        return collection

    def clear_collection_image(self, *, collection_gid: str) -> Dict[str, Any]:
        self._assert_write_shop_binding()
        gid = self._ensure_collection_gid(collection_gid)
        mutation = """
        mutation CollectionUpdateImage($input: CollectionInput!) {
          collectionUpdate(input: $input) {
            collection {
              id
              title
              updatedAt
              image { url altText }
            }
            userErrors { field message }
          }
        }
        """
        data = self._post(
            mutation,
            {"input": {"id": gid, "image": None}},
        )
        res = data.get("collectionUpdate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify collectionUpdate errors: {msg}")
        collection = res.get("collection")
        if not isinstance(collection, dict):
            raise RuntimeError("Shopify collectionUpdate did not return collection.")
        return collection

    def _bulk_run_query(self, graphql_query: str) -> str:
        return self._run_bulk_query(graphql_query)

    def _bulk_poll_current(self, *, poll_seconds: float = 2.0, timeout_seconds: float = 60 * 30) -> Dict[str, Any]:
        query = """
        query CurrentBulk {
          currentBulkOperation {
            id
            status
            errorCode
            createdAt
            completedAt
            objectCount
            fileSize
            url
            partialDataUrl
          }
        }
        """
        t0 = time.time()
        while True:
            data = self._post(query, {})
            op = data.get("currentBulkOperation") or {}
            if not op:
                # no job (yet)
                time.sleep(poll_seconds)
                if time.time() - t0 > timeout_seconds:
                    raise RuntimeError("Bulk poll timeout (no currentBulkOperation)")
                continue

            status = str(op.get("status") or "")
            if status in {"COMPLETED", "FAILED", "CANCELED"}:
                return op

            time.sleep(poll_seconds)
            if time.time() - t0 > timeout_seconds:
                raise RuntimeError(f"Bulk poll timeout (status={status})")

    def staged_upload_create(
        self,
        file_size: int,
        *,
        mime_type: str = "text/jsonl",
    ) -> Dict[str, Any]:
        mutation = """
        mutation StagedUploadsCreate($input: [StagedUploadInput!]!) {
          stagedUploadsCreate(input: $input) {
            stagedTargets {
              url
              resourceUrl
              parameters { name value }
            }
            userErrors { field message }
          }
        }
        """
        variables = {
            "input": [
                {
                    "resource": "BULK_MUTATION_VARIABLES",
                    "filename": "bulk_apply.jsonl",
                    "mimeType": str(mime_type),
                    "httpMethod": "POST",
                    "fileSize": str(int(file_size)),
                }
            ]
        }
        data = self._post(mutation, variables)
        res = data.get("stagedUploadsCreate") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"stagedUploadsCreate errors: {msg}")
        targets = res.get("stagedTargets") or []
        if not targets:
            raise RuntimeError("stagedUploadsCreate returned no staged target")
        target = targets[0] or {}
        return {
            "url": str(target.get("url") or ""),
            "resourceUrl": str(target.get("resourceUrl") or ""),
            "parameters": list(target.get("parameters") or []),
        }

    def upload_to_staged(self, url: str, parameters: List[Dict[str, Any]], file_path: str) -> None:
        if not url:
            raise RuntimeError("Staged upload URL is missing")
        path = Path(file_path)
        if not path.exists():
            raise RuntimeError(f"Staged upload file does not exist: {path}")

        form = {str(p.get("name") or ""): str(p.get("value") or "") for p in (parameters or []) if str(p.get("name") or "")}
        with path.open("rb") as fh:
            files = {"file": (path.name, fh, "text/jsonl")}
            resp = requests.post(str(url), data=form, files=files, timeout=120)
            resp.raise_for_status()

    def bulk_operation_run_mutation(self, mutation: str, staged_upload_path: str) -> str:
        self._assert_write_shop_binding()
        self._ensure_no_running_bulk()
        gql = """
        mutation BulkRun($mutation: String!, $stagedUploadPath: String!) {
          bulkOperationRunMutation(mutation: $mutation, stagedUploadPath: $stagedUploadPath) {
            bulkOperation { id status }
            userErrors { field message }
          }
        }
        """
        data = self._post(gql, {"mutation": str(mutation or ""), "stagedUploadPath": str(staged_upload_path or "")})
        res = data.get("bulkOperationRunMutation") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"bulkOperationRunMutation errors: {msg}")
        op = res.get("bulkOperation") or {}
        gid = str(op.get("id") or "")
        if not gid:
            raise RuntimeError("bulkOperationRunMutation returned no id")
        return gid

    def bulkOperationRunMutation(self, mutation: str, stagedUploadPath: str) -> str:
        """Compatibility wrapper for callers using Shopify naming."""
        return self.bulk_operation_run_mutation(mutation, stagedUploadPath)

    def poll_bulk_operation(
        self,
        *,
        expect_id: str | None = None,
        poll_seconds: float = 2.5,
        timeout_seconds: float = 60 * 45,
    ) -> Dict[str, Any]:
        return self._poll_bulk_until_done(
            expect_id=expect_id,
            poll_seconds=poll_seconds,
            timeout_seconds=timeout_seconds,
        )

    def download_bulk_result_jsonl(self, url: str) -> List[str]:
        if not url:
            return []
        resp = requests.get(str(url), timeout=120, stream=True)
        resp.raise_for_status()
        lines: List[str] = []
        for raw in resp.iter_lines(decode_unicode=True):
            if raw is None:
                continue
            s = str(raw).strip()
            if s:
                lines.append(s)
        return lines



    def delete_collection(self, collection_gid: str) -> None:
        """Delete a collection."""
        self._assert_write_shop_binding()
        self._ensure_collection_gid(collection_gid)
        mutation_input = """
        mutation CollectionDelete($input: CollectionDeleteInput!) {
          collectionDelete(input: $input) {
            deletedCollectionId
            userErrors { field message }
          }
        }
        """
        mutation_legacy = """
        mutation CollectionDelete($id: ID!) {
          collectionDelete(id: $id) {
            deletedCollectionId
            userErrors { field message }
          }
        }
        """

        try:
            data = self._post(mutation_input, {"input": {"id": collection_gid}})
        except Exception as e:
            # Backward compatibility with older API variants that still expect `id`.
            msg = str(e).lower()
            should_try_legacy = (
                "unknown type 'collectiondeleteinput'" in msg
                or "doesn't accept argument 'input'" in msg
                or "missing required arguments: id" in msg
            )
            if not should_try_legacy:
                raise
            data = self._post(mutation_legacy, {"id": collection_gid})

        res = data.get("collectionDelete") or {}
        errs = res.get("userErrors") or []
        if errs:
            msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
            raise RuntimeError(f"Shopify collectionDelete errors: {msg}")

    def get_collection_basic(self, collection_gid: str) -> Dict[str, Any]:
        """Fetch collection metadata used by local UI refresh after create/edit."""
        if not collection_gid:
            return {}

        query = """
        query GetCollection($id: ID!) {
          collection(id: $id) {
            id
            handle
            title
            descriptionHtml
            sortOrder
            updatedAt
            productsCount {
              count
            }
            image {
              url
              altText
              width
              height
            }
                ruleSet {
                  appliedDisjunctively
                  rules {
                    column
                    relation
                    condition
                    conditionObject {
                      __typename
                      ... on CollectionRuleCategoryCondition {
                        value {
                          ... on TaxonomyCategory {
                            id
                            name
                            fullName
                          }
                        }
                      }
                      ... on CollectionRuleMetafieldCondition {
                        metafieldDefinition {
                          id
                          namespace
                          key
                          name
                          ownerType
                          useAsCollectionCondition
                          type { name }
                        }
                      }
                    }
                  }
                }
          }
        }
        """

        data = self._post(query, {"id": collection_gid})
        col = data.get("collection")
        return col if isinstance(col, dict) else {}

    def collection_add_products(self, collection_gid: str, product_gids: List[str]) -> None:
        self._assert_write_shop_binding()
        self._ensure_collection_gid(collection_gid)
        if not collection_gid:
            return
        gids = [str(g or "").strip() for g in (product_gids or []) if str(g or "").strip()]
        if not gids:
            return
        uniq: List[str] = []
        seen: set[str] = set()
        for gid in gids:
            if gid in seen:
                continue
            seen.add(gid)
            uniq.append(gid)

        mutation = """
        mutation CollectionAddProducts($id: ID!, $productIds: [ID!]!) {
          collectionAddProducts(id: $id, productIds: $productIds) {
            userErrors { field message }
          }
        }
        """
        for i in range(0, len(uniq), 250):
            chunk = uniq[i:i + 250]
            data = self._post(mutation, {"id": collection_gid, "productIds": chunk})
            res = data.get("collectionAddProducts") or {}
            errs = res.get("userErrors") or []
            if errs:
                msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
                raise RuntimeError(f"Shopify collectionAddProducts errors: {msg}")

    def collection_remove_products(self, collection_gid: str, product_gids: List[str]) -> None:
        self._assert_write_shop_binding()
        self._ensure_collection_gid(collection_gid)
        if not collection_gid:
            return
        gids = [str(g or "").strip() for g in (product_gids or []) if str(g or "").strip()]
        if not gids:
            return
        uniq: List[str] = []
        seen: set[str] = set()
        for gid in gids:
            if gid in seen:
                continue
            seen.add(gid)
            uniq.append(gid)

        mutation = """
        mutation CollectionRemoveProducts($id: ID!, $productIds: [ID!]!) {
          collectionRemoveProducts(id: $id, productIds: $productIds) {
            userErrors { field message }
          }
        }
        """
        for i in range(0, len(uniq), 250):
            chunk = uniq[i:i + 250]
            data = self._post(mutation, {"id": collection_gid, "productIds": chunk})
            res = data.get("collectionRemoveProducts") or {}
            errs = res.get("userErrors") or []
            if errs:
                msg = "; ".join(f"{e.get('field')}: {e.get('message')}" for e in errs)
                raise RuntimeError(f"Shopify collectionRemoveProducts errors: {msg}")

    def get_metaobjects_by_ids(self, ids: List[str]) -> List[Dict[str, Any]]:
        ids = [i for i in ids if i]
        if not ids:
            return []

        query = """
        query MetaobjectsByIds($ids: [ID!]!) {
          nodes(ids: $ids) {
            ... on Metaobject {
              id
              type
              handle
              updatedAt
              fields { key value }
            }
          }
        }
        """

        out: List[Dict[str, Any]] = []
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            data = self._post(query, {"ids": chunk})
            nodes = data.get("nodes") or []
            if isinstance(nodes, list):
                for node in nodes:
                    if isinstance(node, dict) and node.get("id"):
                        out.append(node)
        return out

    def list_collection_products(self, collection_gid: str, *, page_size: int = 250) -> List[Dict[str, Any]]:
        """List products belonging to a collection (manual or smart)."""
        if not collection_gid:
            return []

        query = """
        query CollectionProducts($id: ID!, $cursor: String, $n: Int!) {
          collection(id: $id) {
            id
            title
            products(first: $n, after: $cursor) {
              edges {
                cursor
                node {
                  id
                  title
                  handle
                  vendor
                  productType
                  status
                }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """

        out: List[Dict[str, Any]] = []
        cursor: Optional[str] = None

        while True:
            data = self._post(query, {"id": collection_gid, "cursor": cursor, "n": int(page_size)})
            col = data.get("collection") or {}
            prod_conn = col.get("products") or {}
            edges = prod_conn.get("edges") or []

            for e in edges:
                node = (e or {}).get("node") or {}
                if node:
                    out.append(node)

            pi = prod_conn.get("pageInfo") or {}
            if not pi.get("hasNextPage"):
                break
            cursor = pi.get("endCursor")

        return out

    def list_collection_products_page(
            self,
            collection_gid: str,
            *,
            cursor: Optional[str] = None,
            page_size: int = 250,
    ) -> Dict[str, Any]:
        """Fetch ONE page of products for a collection.

        Returns:
          {
            "products": [ {id,title,handle,vendor,productType,status}, ... ],
            "end_cursor": "...",
            "has_next_page": True/False,
          }
        """
        if not collection_gid:
            return {"products": [], "end_cursor": None, "has_next_page": False}

        query = """
        query CollectionProducts($id: ID!, $cursor: String, $n: Int!) {
          collection(id: $id) {
            id
            title
            products(first: $n, after: $cursor) {
              edges {
                cursor
                node {
                  id
                  title
                  handle
                  vendor
                  productType
                  status
                }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """

        data = self._post(query, {"id": collection_gid, "cursor": cursor, "n": int(page_size)})
        col = data.get("collection") or {}
        conn = col.get("products") or {}

        edges = conn.get("edges") or []
        products: List[Dict[str, Any]] = []
        for e in edges:
            node = (e or {}).get("node") or {}
            if node:
                products.append(node)

        pi = conn.get("pageInfo") or {}
        return {
            "products": products,
            "end_cursor": pi.get("endCursor"),
            "has_next_page": bool(pi.get("hasNextPage")),
        }
