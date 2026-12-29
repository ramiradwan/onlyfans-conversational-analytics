import { desktopDownload } from '../build.mjs';
import { requireCustomerRelease } from '../runtime/customer-release-config.mts';

requireCustomerRelease(desktopDownload);
console.log('Customer release configuration is ready for Chrome packaging.');
