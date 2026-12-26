import os

from aws_cdk import App, Environment

from hospital_invoice_intelligence.configuration import deployment_config
from hospital_invoice_intelligence.pipeline_config import load_pipeline_config
from hospital_invoice_intelligence.pipeline_stack import InvoicePipelineStack

app = App()
dev = deployment_config(app.node.try_get_context("environment"), os.environ,
                        context_alias=app.node.try_get_context("env"))["aws"]
InvoicePipelineStack(app, "HospitalInvoiceDeliveryStack", config=load_pipeline_config(dev["account"]),
                     env=Environment(account=dev["account"], region=dev["region"]))
app.synth()
