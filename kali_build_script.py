#!/usr/bin/env python3
"""
OCI Kali Linux Image Builder & Marketplace Publisher
- Starts builder VM
- Downloads Kali cloud image
- Converts raw to qcow2
- Uploads to Object Storage
- Creates custom image
- Publishes to OCI Marketplace
"""

import oci
import paramiko
import time
import logging
import os
import sys
from pathlib import Path
from typing import Dict, Optional

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler('kali_image_builder.log'),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


class OCIPrincipalHelper:
    """Handle Instance Principals authentication"""
    
    @staticmethod
    def get_signer():
        """Get instance principals signer"""
        try:
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
            logger.info("✓ Instance Principals authentication successful")
            return signer
        except Exception as e:
            logger.error(f"✗ Instance Principals failed: {e}")
            sys.exit(1)
    
    @staticmethod
    def get_compute_client(signer):
        return oci.core.ComputeClient(config={}, signer=signer)
    
    @staticmethod
    def get_virtual_network_client(signer):
        return oci.core.VirtualNetworkClient(config={}, signer=signer)
    
    @staticmethod
    def get_object_storage_client(signer):
        return oci.object_storage.ObjectStorageClient(config={}, signer=signer)
    
    @staticmethod
    def get_marketplace_client(signer):
        return oci.marketplace.MarketplaceClient(config={}, signer=signer)
    
    @staticmethod
    def get_identity_client(signer):
        return oci.identity.IdentityClient(config={}, signer=signer)


class KaliImageBuilder:
    """Main orchestrator for building Kali Linux image on OCI"""
    
    def __init__(self, config: Dict):
        self.config = config
        self.signer = OCIPrincipalHelper.get_signer()
        self.compute_client = OCIPrincipalHelper.get_compute_client(self.signer)
        self.vcn_client = OCIPrincipalHelper.get_virtual_network_client(self.signer)
        self.object_storage_client = OCIPrincipalHelper.get_object_storage_client(self.signer)
        self.marketplace_client = OCIPrincipalHelper.get_marketplace_client(self.signer)
        self.identity_client = OCIPrincipalHelper.get_identity_client(self.signer)
        
        # Instance details
        self.instance_id = None
        self.public_ip = None
        self.private_key_path = None
    
    def get_config_value(self, key: str, default: Optional[str] = None) -> str:
        """Get config value from dict or environment"""
        value = self.config.get(key) or os.environ.get(key.upper())
        if not value and default is None:
            raise ValueError(f"Missing required configuration: {key}")
        return value or default
    
    def create_compute_instance(self) -> str:
        """Launch a builder instance and return its OCID"""
        logger.info("🚀 Launching builder instance...")
        
        # Get configuration
        compartment_id = self.get_config_value('compartment_id')
        availability_domain = self.get_config_value('availability_domain')
        subnet_id = self.get_config_value('subnet_id')
        shape = self.get_config_value('shape', 'VM.Standard.E4.Flex')
        
        # Get image OCID (Oracle Linux 9)
        image_id = self.get_image_ocid("Oracle Linux", "9")
        
        # Create SSH key
        self.private_key_path = self.create_ssh_key()
        
        # Cloud-init script to install required packages
        cloud_init = '''#!/bin/bash
set -e
exec > /var/log/kali_builder.log 2>&1

echo "=== Starting Kali Image Builder Setup ==="

# Update system
dnf update -y

# Install required packages
dnf install -y qemu-img xz tar sshpass

# Install Python and OCI CLI
dnf install -y python3 python3-pip
pip3 install oci-cli

# Configure SSH for root login
sed -i 's/#PermitRootLogin yes/PermitRootLogin yes/' /etc/ssh/sshd_config
systemctl restart sshd

echo "=== Builder Setup Complete ==="
'''
        
        instance_details = oci.core.models.LaunchInstanceDetails(
            compartment_id=compartment_id,
            availability_domain=availability_domain,
            shape=shape,
            display_name="kali-image-builder",
            metadata={
                "ssh_authorized_keys": self.get_public_key_content(),
                "user_data": self.cloud_init_to_base64(cloud_init)
            },
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image_id,
                boot_volume_size_in_gbs=50
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id,
                assign_public_ip=True,
                display_name="kali-builder-vnic"
            ),
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=2,
                memory_in_gbs=16
            )
        )
        
        response = self.compute_client.launch_instance(instance_details)
        self.instance_id = response.data.id
        
        logger.info(f"✓ Instance launched: {self.instance_id}")
        logger.info("⏳ Waiting for instance to be RUNNING...")
        
        # Wait for instance to be RUNNING
        oci.wait_until(
            self.compute_client,
            self.compute_client.get_instance(self.instance_id),
            'lifecycle_state',
            'RUNNING',
            max_wait_seconds=600
        )
        
        logger.info("✓ Instance is RUNNING")
        return self.instance_id
    
    def get_image_ocid(self, os_name: str, version: str) -> str:
        """Get latest image OCID for Oracle Linux"""
        compartment_id = self.get_config_value('tenancy_id') or self.get_config_value('compartment_id')
        
        response = self.compute_client.list_images(
            compartment_id=compartment_id,
            operating_system=os_name,
            operating_system_version=version,
            sort_by="TIMECREATED",
            sort_order="DESC",
            lifecycle_state="AVAILABLE"
        )
        
        if not response.data:
            raise ValueError(f"No image found for {os_name} {version}")
        
        return response.data[0].id
    
    def create_ssh_key(self) -> str:
        """Create SSH key pair for instance access"""
        key_path = Path.home() / ".oci" / "kali_builder_key"
        key_path.mkdir(mode=0o700, exist_ok=True)
        
        private_key = key_path / "id_rsa"
        public_key = key_path / "id_rsa.pub"
        
        if not private_key.exists():
            logger.info("🔑 Generating SSH key pair...")
            os.system(f'ssh-keygen -t rsa -b 2048 -f {private_key} -N "" -q')
            os.chmod(private_key, 0o600)
        
        self.private_key_path = str(private_key)
        return str(private_key)
    
    def get_public_key_content(self) -> str:
        """Get contents of public SSH key"""
        public_key = Path(self.private_key_path).with_suffix('.pub')
        return public_key.read_text().strip()
    
    @staticmethod
    def cloud_init_to_base64(cloud_init_script: str) -> str:
        """Convert cloud-init script to base64"""
        import base64
        return base64.b64encode(cloud_init_script.encode()).decode()
    
    def wait_for_instance_connectivity(self):
        """Wait until instance is accessible via SSH"""
        logger.info("⏳ Waiting for instance connectivity...")
        
        # Get public IP
        vnic_attachments = self.compute_client.list_vnic_attachments(
            compartment_id=self.get_config_value('compartment_id'),
            instance_id=self.instance_id
        )
        
        vnic = self.vcn_client.get_vnic(vnic_attachments.data[0].vnic_id)
        self.public_ip = vnic.data.public_ip
        
        if not self.public_ip:
            raise ValueError("No public IP assigned to instance")
        
        logger.info(f"✓ Instance public IP: {self.public_ip}")
        
        # Wait for SSH to be available
        import socket
        max_retries = 30
        for i in range(max_retries):
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(10)
                result = sock.connect_ex((self.public_ip, 22))
                sock.close()
                
                if result == 0:
                    logger.info("✓ SSH is accessible")
                    time.sleep(30)  # Extra wait for cloud-init
                    return
            except Exception as e:
                logger.debug(f"Connection attempt {i+1} failed: {e}")
            
            time.sleep(10)
        
        raise TimeoutError("Instance not accessible via SSH after timeout")
    
    def execute_remote_command(self, command: str, timeout: int = 300) -> str:
        """Execute command on remote instance via SSH"""
        import paramiko
        from paramiko.ssh_exception import SSHException
        
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        
        try:
            ssh.connect(
                self.public_ip,
                username="opc",
                key_filename=self.private_key_path,
                timeout=30,
                look_for_keys=False
            )
            
            logger.info(f"🖥️  Executing: {command[:60]}...")
            stdin, stdout, stderr = ssh.exec_command(command, timeout=timeout)
            
            exit_code = stdout.channel.recv_exit_status()
            output = stdout.read().decode()
            error = stderr.read().decode()
            
            if exit_code != 0:
                logger.error(f"✗ Command failed: {error}")
                raise Exception(f"Remote command failed: {error}")
            
            return output
            
        except SSHException as e:
            logger.error(f"SSH connection failed: {e}")
            raise
        finally:
            ssh.close()
    
    def download_and_convert_kali_image(self) -> str:
        """Download Kali image, extract and convert to qcow2"""
        logger.info("📥 Starting Kali image download and conversion...")
        
        # Define working directory and file paths
        work_dir = "/home/opc/kali-build"
        kali_tar = f"{work_dir}/kali.tar.xz"
        raw_image = f"{work_dir}/disk.raw"
        qcow2_image = f"{work_dir}/kali-linux.qcow2"
        
        # Create build directory
        self.execute_remote_command(f"mkdir -p {work_dir}")
        
        # Download Kali Linux cloud image (using current 2025.3 release)
        kali_url = "https://kali.download/cloud-images/kali-2025.3/kali-linux-2025.3-cloud-genericcloud-amd64.tar.xz"
        logger.info(f"📥 Downloading from: {kali_url}")
        
        self.execute_remote_command(
            f"wget -q --show-progress {kali_url} -O {kali_tar}",
            timeout=1800  # 30 minutes
        )
        
        # Extract tar.xz
        logger.info("📦 Extracting archive...")
        self.execute_remote_command(f"tar -xf {kali_tar} -C {work_dir}")
        
        # Find raw image
        raw_files = self.execute_remote_command(f"find {work_dir} -name '*.raw' -type f").strip()
        if not raw_files:
            raise FileNotFoundError("No .raw file found in extracted archive")
        
        actual_raw_image = raw_files.split('\n')[0]
        logger.info(f"✓ Found raw image: {actual_raw_image}")
        
        # Convert to qcow2
        logger.info("🔄 Converting raw to qcow2 format...")
        self.execute_remote_command(
            f"qemu-img convert -f raw -O qcow2 {actual_raw_image} {qcow2_image}",
            timeout=600
        )
        
        # Verify conversion
        image_info = self.execute_remote_command(f"qemu-img info {qcow2_image}")
        logger.info(f"✓ Image info:\n{image_info}")
        
        return qcow2_image
    
    def upload_to_object_storage(self, local_path: str) -> str:
        """Upload qcow2 image to OCI Object Storage"""
        logger.info("☁️  Uploading to Object Storage...")
        
        namespace = self.get_config_value('object_storage_namespace')
        bucket_name = self.get_config_value('bucket_name')
        region = self.get_config_value('region')
        
        # Generate object name
        object_name = f"kali-linux-{int(time.time())}.qcow2"
        
        # Get pre-authenticated request URL for uploading
        par_details = oci.object_storage.models.CreatePreauthenticatedRequestDetails(
            name=f"kali-upload-{int(time.time())}",
            object_name=object_name,
            access_type="ObjectWrite",
            time_expires=time.time() + 3600  # 1 hour
        )
        
        par = self.object_storage_client.create_preauthenticated_request(
            namespace_name=namespace,
            bucket_name=bucket_name,
            create_preauthenticated_request_details=par_details
        )
        
        # Upload using curl from instance (faster than Python SDK)
        upload_url = f"https://objectstorage.{region}.oraclecloud.com{par.data.access_uri}"
        
        logger.info(f"📤 Uploading {local_path} to {bucket_name}/{object_name}")
        self.execute_remote_command(
            f"curl -X PUT -H 'Content-Type: application/octet-stream' "
            f"--upload-file {local_path} '{upload_url}'",
            timeout=7200  # 2 hours for large image
        )
        
        logger.info(f"✓ Upload complete: {object_name}")
        return object_name
    
    def create_custom_image(self, object_name: str) -> str:
        """Create custom image from Object Storage object"""
        logger.info("🖼️  Creating custom image...")
        
        compartment_id = self.get_config_value('compartment_id')
        namespace = self.get_config_value('object_storage_namespace')
        bucket_name = self.get_config_value('bucket_name')
        
        image_details = oci.core.models.CreateImageDetails(
            compartment_id=compartment_id,
            display_name=f"Kali Linux 2025.3 - {int(time.time())}",
            image_source_details=oci.core.models.ImageSourceViaObjectStorageTupleDetails(
                namespace_name=namespace,
                bucket_name=bucket_name,
                object_name=object_name,
                source_image_type="QCOW2"
            ),
            operating_system="Linux",
            operating_system_version="Kali Linux 2025.3",
            launch_mode="PARAVIRTUALIZED"
        )
        
        response = self.compute_client.create_image(image_details)
        image_id = response.data.id
        
        logger.info(f"✓ Image creation initiated: {image_id}")
        
        # Wait for image to be AVAILABLE
        logger.info("⏳ Waiting for image to become AVAILABLE...")
        oci.wait_until(
            self.compute_client,
            self.compute_client.get_image(image_id),
            'lifecycle_state',
            'AVAILABLE',
            max_wait_seconds=7200  # 2 hours
        )
        
        logger.info("✓ Custom image is now AVAILABLE")
        return image_id
    
    def create_marketplace_listing(self, image_id: str) -> str:
        """Create and publish OCI Marketplace listing"""
        logger.info("🛒 Creating Marketplace listing...")
        
        # Get tenancy information
        tenancy_id = self.get_config_value('tenancy_id')
        compartment_id = self.get_config_value('compartment_id')
        
        # Create listing details
        listing_details = oci.marketplace.models.CreatePublicationDetails(
            compartment_id=compartment_id,
            name="Kali Linux 2025.3 - Penetration Testing Platform",
            short_description="Official Kali Linux cloud image for security testing",
            long_description="""# Kali Linux 2025.3

Kali Linux is a Debian-derived Linux distribution designed for digital forensics and penetration testing.
This is a custom-built image for OCI with all cloud prerequisites configured.

## Features
- Pre-configured with cloud-init
- SSH enabled by default
- Optimized for OCI
- Latest Kali tools and packages

## Usage
Login with username 'kali' using SSH keys.

## Support
Community support via Kali Linux forums.
            """,
            support_contacts=[
                oci.marketplace.models.SupportContact(
                    name="Kali Linux Community",
                    email="support@kali.org"
                )
            ],
            support_link="https://forums.kali.org",
            listing_type="COMMUNITY",
            categories=["Security", "Operating Systems", "Linux"],
            package_type="IMAGE",
            pricing_types=["FREE"],
            supported_operating_systems=[
                oci.marketplace.models.OperatingSystem(
                    name="Kali Linux",
                    version="2025.3"
                )
            ],
            regions=[oci.marketplace.models.Region(
                code=self.get_config_value('region'),
                image_id=image_id
            )],
            allowed_operations=["PROVISION", "UPDATE", "DELETE"],
            tags={"kali": "true", "version": "2025.3", "source": "cloud-image"}
        )
        
        response = self.marketplace_client.create_publication(listing_details)
        listing_id = response.data.id
        
        logger.info(f"✓ Marketplace listing created: {listing_id}")
        
        # Submit for review (required for publishing)
        logger.info("📤 Submitting listing for review...")
        self.marketplace_client.update_publication(
            listing_id,
            oci.marketplace.models.UpdatePublicationDetails(
                lifecycle_state="INREVIEW"
            )
        )
        
        logger.info("✓ Listing submitted for review. Monitor OCI Console for approval.")
        return listing_id
    
    def terminate_builder_instance(self):
        """Clean up builder instance"""
        if self.instance_id and self.get_config_value('cleanup', 'true') == 'true':
            logger.info("🧹 Terminating builder instance...")
            self.compute_client.terminate_instance(
                self.instance_id,
                oci.core.models.TerminateInstanceDetails(preserve_boot_volume=False)
            )
            
            oci.wait_until(
                self.compute_client,
                self.compute_client.get_instance(self.instance_id),
                'lifecycle_state',
                'TERMINATED',
                succeed_on_not_found=True,
                max_wait_seconds=600
            )
            
            logger.info("✓ Builder instance terminated")
    
    def run_full_workflow(self):
        """Execute the complete workflow"""
        logger.info("🎯 Starting Kali Linux image builder workflow")
        
        try:
            # Step 1: Create instance
            self.create_compute_instance()
            
            # Step 2: Wait for connectivity
            self.wait_for_instance_connectivity()
            
            # Step 3: Download and convert image
            qcow2_path = self.download_and_convert_kali_image()
            
            # Step 4: Upload to Object Storage
            object_name = self.upload_to_object_storage(qcow2_path)
            
            # Step 5: Create custom image
            image_id = self.create_custom_image(object_name)
            
            # Step 6: Create marketplace listing
            listing_id = self.create_marketplace_listing(image_id)
            
            logger.info("🎉 Workflow completed successfully!")
            logger.info(f"   Custom Image OCID: {image_id}")
            logger.info(f"   Marketplace Listing ID: {listing_id}")
            
            return {
                'image_id': image_id,
                'listing_id': listing_id,
                'instance_id': self.instance_id
            }
            
        except Exception as e:
            logger.error(f"✗ Workflow failed: {e}", exc_info=True)
            raise
        finally:
            # Clean up
            self.terminate_builder_instance()


def main():
    """Main execution function"""
    
    # Configuration - load from environment or dict
    config = {
        'compartment_id': os.environ.get('OCI_COMPARTMENT_ID'),
        'tenancy_id': os.environ.get('OCI_TENANCY_ID'),
        'availability_domain': os.environ.get('OCI_AVAILABILITY_DOMAIN'),
        'subnet_id': os.environ.get('OCI_SUBNET_ID'),
        'region': os.environ.get('OCI_REGION', 'us-ashburn-1'),
        'object_storage_namespace': os.environ.get('OCI_OS_NAMESPACE'),
        'bucket_name': os.environ.get('OCI_BUCKET_NAME', 'kali-images'),
        'shape': os.environ.get('OCI_SHAPE', 'VM.Standard.E4.Flex'),
        'cleanup': os.environ.get('CLEANUP', 'true')
    }
    
    # Validate required config
    required = ['compartment_id', 'tenancy_id', 'availability_domain', 
                'subnet_id', 'object_storage_namespace']
    
    missing = [key for key in required if not config[key]]
    if missing:
        logger.error(f"Missing required environment variables: {', '.join(missing)}")
        logger.error("Please set: OCI_COMPARTMENT_ID, OCI_TENANCY_ID, "
                    "OCI_AVAILABILITY_DOMAIN, OCI_SUBNET_ID, OCI_OS_NAMESPACE")
        sys.exit(1)
    
    # Execute workflow
    builder = KaliImageBuilder(config)
    
    try:
        result = builder.run_full_workflow()
        
        print("\n" + "="*60)
        print("KALI LINUX IMAGE BUILDER - COMPLETE")
        print("="*60)
        print(f"Custom Image OCID:  {result['image_id']}")
        print(f"Marketplace ID:     {result['listing_id']}")
        print(f"Builder Instance:   {result['instance_id']}")
        print("="*60)
        print("\nNext steps:")
        print("1. Monitor marketplace approval in OCI Console")
        print("2. Share listing ID with tenants")
        print("3. Test image provisioning before full publication")
        
    except Exception as e:
        logger.error(f"Fatal error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()