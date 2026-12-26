#!/usr/bin/env python3
import os

import aws_cdk as cdk

from hospital_invoice_intelligence.configuration import deployment_config
from hospital_invoice_intelligence.hospital_invoice_intelligence_stack import HospitalInvoiceIntelligenceStack


app = cdk.App()
config = deployment_config(
    app.node.try_get_context("environment"), os.environ, context_alias=app.node.try_get_context("env"),
)
HospitalInvoiceIntelligenceStack(app, "HospitalInvoiceIntelligenceStack", config=config)
app.synth()
