resource "azurerm_mssql_database" "orders" {
  name = "orders"
}

resource "azurerm_kubernetes_cluster" "main" {
  name = "acme-aks"
}
