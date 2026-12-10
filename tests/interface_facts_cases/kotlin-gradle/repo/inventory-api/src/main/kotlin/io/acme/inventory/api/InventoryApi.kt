package io.acme.inventory.api

import io.acme.orders.client.OrderClient
import io.acme.inventory.api.dto.StockDto

interface InventoryApi {
    fun stock(sku: String): StockDto
}
