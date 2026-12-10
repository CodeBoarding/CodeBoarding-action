package io.acme.inventory.api.dto

import com.fasterxml.jackson.annotation.JsonProperty;

data class StockDto(@JsonProperty("sku") val sku: String)
