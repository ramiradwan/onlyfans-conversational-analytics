// src/types/config.ts  
export interface FastAPIConfig {  
  FASTAPI_WS_URL: string;  
  API_BASE_URL: string;  
  VERSION: string;  
  BRIDGE_ROLE?: 'creator' | 'operator';
  USER_ID?: string;  
  CREATOR_ID?: string;  
  BRIDGE_BINDING?: string;
  BRIDGE_AUTH_TICKET?: string;
  ACCOUNT_PASSKEY_ENABLED?: boolean;
  /** The browser whose extension is paired. The desktop opens pages there. */
  PAIRED_BROWSER?: 'chrome' | 'edge';
  SETUP_TRANSFER_RECEIVER_URL?: string;
}
