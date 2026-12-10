package io.acme.orders.client;

import io.acme.orders.client.model.Order;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.List;

public class OrderClient {
    private final ObjectMapper mapper = new ObjectMapper();
    public List<Order> list() { return List.of(); }
}
