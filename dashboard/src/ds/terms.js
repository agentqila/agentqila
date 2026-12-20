// The product's word for a catalog (owner decision 2026-11-18). Label only: API paths, routes, JSON keys, test ids and audit
// action names keep "catalog".
export const CATALOG_LABEL = 'Catalog'
export const CATALOG_LABEL_PLURAL = 'Catalogs'
export const CATALOG_HINT = 'a set of namespaces and their assets'
export const catalogWord = (n = 1) => (n === 1 ? CATALOG_LABEL : CATALOG_LABEL_PLURAL).toLowerCase()
