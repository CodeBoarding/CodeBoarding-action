/*
 * import io.fake.BlockCommented;
 */
package io.acme.orders.service;

import java.util.List;
import javax.sql.DataSource;
import javax.inject.Inject;
import io.acme.orders.client.OrderClient;
import io.acme.pricing.client.PriceClient;
import com.google.common.collect.*;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import io.acme.events.Envelope.Header;
import static com.google.common.base.Preconditions.*;
// import io.fake.LineCommented;

public class OrderService {
    private static final Logger LOG = LoggerFactory.getLogger(OrderService.class);
    private static final String S = "import io.fake.InString;";
    private static final String B = """
        import io.fake.InTextBlock;
        """;
}
